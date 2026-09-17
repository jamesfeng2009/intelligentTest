"""Hermes 三层记忆（四期 A2）。

① 用户记忆：chat_memories 表，按 user_id + project_id 隔离，每用户 100 条，
   priority 优先、access_at LRU 淘汰；每轮按关键词自动召回注入系统提示。
② 项目知识：复用 knowledge.retriever（search_knowledge 工具），不在此重复实现。
③ 组织级缺陷库：本地 JSONL writeback（无独立表时降级可用），检索时合并召回。
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from web.models import ChatMemory

MAX_PER_USER = 100
_DEFECT_FILE = Path(__file__).resolve().parent.parent.parent / "data" / "hermes_defects.jsonl"


def _now() -> datetime:
    return datetime.now()


class MemoryManager:
    """用户记忆 + 组织缺陷库的读写。所有方法同步（DB），由引擎用 to_thread 包装。"""

    def __init__(self, db: Session, user_id: str, project_id: int | None = None) -> None:
        self.db = db
        self.user_id = user_id
        self.project_id = project_id

    # ---------- ① 用户记忆 ----------
    def store(self, topic: str, content: str, priority: int = 0,
              source: str = "agent") -> dict:
        row = ChatMemory(
            user_id=self.user_id, project_id=self.project_id,
            topic=topic[:128], content=content, priority=int(priority),
            source=source, access_at=_now(),
        )
        self.db.add(row)
        self.db.flush()
        self._evict_if_needed()
        self.db.commit()
        self.db.refresh(row)
        return {"id": row.id, "topic": row.topic, "priority": row.priority}

    def recall(self, query: str, top_k: int = 5) -> list[dict]:
        rows = (self.db.query(ChatMemory)
                .filter(ChatMemory.user_id == self.user_id))
        if self.project_id is not None:
            rows = rows.filter(
                (ChatMemory.project_id == self.project_id) | (ChatMemory.project_id.is_(None))
            )
        rows = rows.order_by(ChatMemory.access_at.desc()).limit(200).all()
        kws = [w for w in re.split(r"[\s,，。、；;：:!?！?]+", query) if len(w) >= 2]
        scored: list[tuple[int, ChatMemory]] = []
        for r in rows:
            text = f"{r.topic} {r.content}"
            score = sum(1 for w in kws if w in text)
            if kws and score == 0:
                continue
            scored.append((score * 100 + r.priority, r))
        scored.sort(key=lambda x: (x[0], x[1].access_at.timestamp()), reverse=True)
        out = []
        for _, r in scored[:top_k]:
            r.access_at = _now()
            out.append({"id": r.id, "topic": r.topic, "content": r.content,
                        "priority": r.priority, "source": r.source})
        self.db.commit()
        return out

    def list_all(self) -> list[dict]:
        rows = (self.db.query(ChatMemory)
                .filter(ChatMemory.user_id == self.user_id)
                .order_by(ChatMemory.access_at.desc()).limit(MAX_PER_USER).all())
        return [{"id": r.id, "topic": r.topic, "content": r.content,
                 "priority": r.priority, "source": r.source} for r in rows]

    def _evict_if_needed(self) -> None:
        """每用户 100 条上限：先按 priority 升序、再按 access_at 升序淘汰最久未用的。"""
        count = self.db.query(ChatMemory).filter(ChatMemory.user_id == self.user_id).count()
        overflow = count - MAX_PER_USER
        if overflow <= 0:
            return
        victims = (self.db.query(ChatMemory)
                   .filter(ChatMemory.user_id == self.user_id)
                   .order_by(ChatMemory.priority.asc(), ChatMemory.access_at.asc())
                   .limit(overflow).all())
        for v in victims:
            self.db.delete(v)

    # ---------- ③ 组织级缺陷库（writeback，无表降级为 JSONL） ----------
    @staticmethod
    def defect_file() -> Path:
        return _DEFECT_FILE

    def defect_writeback(self, defect: dict[str, Any]) -> dict:
        """缺陷库落盘；目录不可写时降级返回标记而非抛崩。"""
        record = {
            "id": defect.get("id") or f"DEF-{int(datetime.now().timestamp())}",
            "project_id": self.project_id,
            "title": defect.get("title", ""),
            "severity": defect.get("severity", "P2"),
            "status": defect.get("status", "open"),
            "detail": defect.get("detail", ""),
            "created_at": _now().isoformat(),
        }
        try:
            _DEFECT_FILE.parent.mkdir(parents=True, exist_ok=True)
            with _DEFECT_FILE.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
            return {"ok": True, "defect": record, "store": "jsonl"}
        except OSError as e:  # noqa: BLE001
            return {"ok": False, "degraded": True, "error": str(e), "defect": record}

    def defect_search(self, query: str, top_k: int = 5) -> list[dict]:
        if not _DEFECT_FILE.exists():
            return []
        kws = [w for w in re.split(r"[\s,，。、；;：:!?！?]+", query) if len(w) >= 2]
        hits: list[dict] = []
        try:
            with _DEFECT_FILE.open("r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if self.project_id is not None and rec.get("project_id") not in (None, self.project_id):
                        continue
                    text = f"{rec.get('title', '')} {rec.get('detail', '')}"
                    score = sum(1 for w in kws if w in text) if kws else 1
                    if score > 0:
                        hits.append((score, rec))
        except OSError:
            return []
        hits.sort(key=lambda x: x[0], reverse=True)
        return [r for _, r in hits[:top_k]]


def render_memory_prompt(memories: list[dict]) -> str:
    """把召回记忆渲染成系统提示片段。"""
    if not memories:
        return ""
    lines = ["【历史记忆（用户长期偏好/结论，请在回答中自然参考）】"]
    for m in memories:
        lines.append(f"- [{m.get('topic','')}] {m.get('content','')}")
    return "\n".join(lines)
