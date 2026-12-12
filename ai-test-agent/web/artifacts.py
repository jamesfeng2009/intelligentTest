"""运行产物受控索引：只暴露已登记的文件 ID，不接受调用方传路径。"""
from __future__ import annotations

import json
import mimetypes
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.orm import Session

from core.config import get_settings
from web import models as m

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
_ALLOWED_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".zip", ".trace", ".webm",
                     ".mp4", ".html", ".json", ".log", ".txt"}


def _artifact_root() -> Path:
    return Path(get_settings().artifacts_dir).resolve()


def register_run_artifacts(db: Session, run: m.AssetRun) -> list[dict]:
    """从步骤的 screenshot/video 字段登记存在的文件；重复调用保持幂等。"""
    root = _artifact_root()
    registered: list[dict] = []
    existing = db.query(m.RunArtifact).filter_by(run_id=run.id).all() if hasattr(m, "RunArtifact") else []
    by_path = {x.storage_path: x for x in existing}

    def walk(value):
        if isinstance(value, dict):
            for key in ("screenshot", "video", "gif", "trace", "path"):
                raw = value.get(key)
                if isinstance(raw, str) and raw:
                    candidate = Path(raw)
                    if not candidate.is_absolute():
                        candidate = root / candidate
                    try:
                        resolved = candidate.resolve(strict=True)
                        resolved.relative_to(root)
                    except (OSError, ValueError):
                        continue
                    if not resolved.is_file() or resolved.stat().st_size > MAX_ARTIFACT_BYTES:
                        continue
                    if resolved.suffix.lower() not in _ALLOWED_SUFFIXES:
                        continue
                    rel = str(resolved.relative_to(root))
                    if rel not in by_path:
                        row = m.RunArtifact(project_id=run.project_id, run_id=run.id,
                                            kind=key, filename=resolved.name[:255],
                                            storage_path=rel, content_type=mimetypes.guess_type(resolved.name)[0]
                                            or "application/octet-stream",
                                            size_bytes=resolved.stat().st_size)
                        db.add(row); db.flush(); by_path[rel] = row
                    registered.append(_dict(by_path[rel]))
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(run.steps or [])
    db.commit()
    return registered


def _dict(row: m.RunArtifact) -> dict:
    return {"artifact_id": row.id, "run_id": row.run_id, "kind": row.kind,
            "filename": row.filename, "size_bytes": row.size_bytes,
            "content_type": row.content_type,
            "download_url": f"/api/asset-artifacts/{row.id}/download",
            "ci_download_url": f"/api/ci/artifacts/{row.id}/download"}


def get_artifact_for_project(db: Session, artifact_id: int, project_id: int) -> tuple[m.RunArtifact, Path]:
    row = db.get(m.RunArtifact, artifact_id)
    if row is None or row.project_id != project_id:
        raise HTTPException(404, {"code": "artifact_not_found", "message": "产物不存在"})
    root = _artifact_root()
    path = (root / row.storage_path).resolve()
    try:
        path.relative_to(root)
    except ValueError:
        raise HTTPException(404, {"code": "artifact_not_found", "message": "产物不存在"})
    if not path.is_file() or path.stat().st_size != row.size_bytes:
        raise HTTPException(404, {"code": "artifact_missing", "message": "产物文件不存在或已变化"})
    return row, path


def list_for_run(db: Session, run_id: int) -> list[dict]:
    rows = db.query(m.RunArtifact).filter_by(run_id=run_id).order_by(m.RunArtifact.id).all()
    return [_dict(x) for x in rows]
