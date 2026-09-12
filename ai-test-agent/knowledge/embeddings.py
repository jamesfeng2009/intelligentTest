"""向量化抽象（T41）：本地 TF-IDF（零依赖、演示即用）+ OpenAI 兼容 embedding 接口（真实模式）。

TF-IDF 向量为稀疏词典投影（规范化），余弦相似度可复算；配置 AI_TEST_EMBEDDING_API_KEY 后切真实模型。

维度一致性：TF-IDF 词表首次 fit 后固化并持久化到 data/tfidf_vocab.json，
跨进程/跨调用保持同一维度（pgvector 的 vector 列要求参与比较的向量维度一致）。
如需重建词表：删除该文件后调用 vectorstore.rebuild 全量重算。
"""
from __future__ import annotations

import json
import math
import os
from collections import Counter
from pathlib import Path
from typing import Protocol


class Embedder(Protocol):
    name: str

    def embed(self, texts: list[str]) -> list[list[float]]: ...


class TfidfEmbedder:
    """本地 TF-IDF：idf 由入库文档统计，向量为词频×idf 的 L2 归一化。

    词表首次 fit 后固化（幂等）并持久化，保证任意时刻向量维度一致。
    """

    name = "tfidf"

    def __init__(self) -> None:
        self._doc_freq: Counter[str] = Counter()
        self._corpus_size = 0
        self._terms: dict[str, int] = {}  # 词 → 维度索引
        self._fitted = False
        self._load()

    @staticmethod
    def _vocab_path() -> Path:
        env = os.environ.get("AI_TEST_TFIDF_VOCAB")
        if env:
            return Path(env)
        return Path(__file__).resolve().parent.parent / "data" / "tfidf_vocab.json"

    def fit(self, documents: list[list[str]]) -> None:
        """统计文档频率并固化词表（首次调用生效，之后幂等；空语料不固化）。

        词表一旦固化即不再随语料变化，新词在旧词表下对应维度为 0（标准 TF-IDF 行为）。
        """
        if self._fitted:
            return
        if not documents or not any(d for d in documents):
            return  # 空语料不固化词表，等待首个真实文档
        seen = [set(d) for d in documents]
        for s in seen:
            for w in s:
                self._doc_freq[w] += 1
        self._corpus_size = max(len(documents), 1)
        self._terms = {w: i for i, w in enumerate(sorted(self._doc_freq))}
        self._fitted = True
        self._save()

    def _save(self) -> None:
        path = self._vocab_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8") as f:
            json.dump(self._terms, f, ensure_ascii=False, sort_keys=True)

    def _load(self) -> None:
        path = self._vocab_path()
        if path.exists():
            try:
                with path.open("r", encoding="utf-8") as f:
                    self._terms = json.load(f)
                self._fitted = True
            except (OSError, ValueError):  # 损坏词表文件按未固化处理，可重建
                self._terms = {}

    def _idf(self, term: str) -> float:
        df = self._doc_freq.get(term, 1)
        return math.log((self._corpus_size + 1) / (df + 1)) + 1.0

    def embed(self, texts: list[str]) -> list[list[float]]:
        from .chunking import tokenize

        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * len(self._terms)
            counts = Counter(tokenize(text))
            for term, c in counts.items():
                idx = self._terms.get(term)
                if idx is not None:
                    vec[idx] = c * self._idf(term)
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out

    def dim(self) -> int:
        return len(self._terms)


class OpenAiEmbedder:
    """OpenAI 兼容 embedding（火山引擎/OpenAI）。配置 AI_TEST_EMBEDDING_API_KEY 启用。"""

    name = "openai"

    def __init__(self) -> None:
        import requests

        self._requests = requests
        self.base_url = os.environ.get("AI_TEST_EMBEDDING_BASE_URL", "https://ark.cn-beijing.volces.com/api/v3")
        self.api_key = os.environ.get("AI_TEST_EMBEDDING_API_KEY", "")
        self.model = os.environ.get("AI_TEST_EMBEDDING_MODEL", "doubao-embedding-large")

    def embed(self, texts: list[str]) -> list[list[float]]:
        resp = self._requests.post(
            f"{self.base_url}/embeddings",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json={"model": self.model, "input": texts},
            timeout=30,
        )
        resp.raise_for_status()
        return [d["embedding"] for d in resp.json()["data"]]


def create_embedder() -> Embedder:
    if os.environ.get("AI_TEST_EMBEDDING_API_KEY"):
        return OpenAiEmbedder()
    return TfidfEmbedder()
