"""Local ONNX embeddings for keyless retrieval.

The default model is BAAI/bge-small-en-v1.5 through fastembed. It needs no API
key. The hashing embedder is used only when that model cannot be loaded.
The eval refuses the hashing fallback so a snapshot cannot silently record it.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterable, List, Optional, Sequence

from core.llm import hashing_embed


LOCAL_EMBED_MODEL = "BAAI/bge-small-en-v1.5"
LOCAL_EMBED_DIM = 384
LOCAL_RERANK_MODEL = "jinaai/jina-reranker-v1-tiny-en"
HASH_FALLBACK_DIM = 1536

_embedder = None
_reranker = None


class LocalEmbedError(RuntimeError):
    """The local ONNX model could not be loaded."""


def cache_dir() -> Path:
    configured = os.getenv("FASTEMBED_CACHE_PATH")
    path = Path(configured) if configured else Path(".smartonboard_cache") / "fastembed"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _vectors(raw: Iterable) -> List[List[float]]:
    cleaned: List[List[float]] = []
    for vector in raw:
        values = getattr(vector, "tolist", lambda: list(vector))()
        cleaned.append([round(float(value), 6) for value in values])
    return cleaned


def load_embedder():
    """Load the ONNX embedder. Raises LocalEmbedError instead of hashing."""
    global _embedder
    if _embedder is not None:
        return _embedder
    try:
        from fastembed import TextEmbedding

        _embedder = TextEmbedding(
            model_name=LOCAL_EMBED_MODEL,
            cache_dir=str(cache_dir()),
            threads=1,
            cuda=False,
            providers=["CPUExecutionProvider"],
        )
    except Exception as exc:
        raise LocalEmbedError(f"Could not load {LOCAL_EMBED_MODEL}: {type(exc).__name__}") from exc
    return _embedder


def load_reranker():
    """Load the cross-encoder used only as an eval experiment."""
    global _reranker
    if _reranker is not None:
        return _reranker
    try:
        from fastembed.rerank.cross_encoder import TextCrossEncoder

        _reranker = TextCrossEncoder(
            model_name=LOCAL_RERANK_MODEL,
            cache_dir=str(cache_dir()),
            threads=1,
            cuda=False,
            providers=["CPUExecutionProvider"],
        )
    except Exception as exc:
        raise LocalEmbedError(f"Could not load {LOCAL_RERANK_MODEL}: {type(exc).__name__}") from exc
    return _reranker


def passage_embed(texts: Sequence[str]) -> List[List[float]]:
    if not texts:
        return []
    model = load_embedder()
    return _vectors(model.passage_embed(list(texts), batch_size=64))


def query_embed(texts: Sequence[str]) -> List[List[float]]:
    if not texts:
        return []
    model = load_embedder()
    return _vectors(model.query_embed(list(texts)))


def rerank_scores(query: str, documents: Sequence[str]) -> List[float]:
    if not documents:
        return []
    model = load_reranker()
    clipped = [(doc or "")[:4000] for doc in documents]
    return [float(score) for score in model.rerank(query, clipped)]


def embed_or_hash(texts: Sequence[str]) -> List[List[float]]:
    """Product path: local model, then hashing if the model cannot load."""
    if not texts:
        return []
    try:
        return passage_embed(texts)
    except LocalEmbedError as exc:
        import logging

        logging.getLogger("smartonboard").warning(
            "local embedding model unavailable (%s); using the hashing embedder",
            exc,
        )
        return hashing_embed(list(texts), dim=HASH_FALLBACK_DIM)


def keep_reranker(hybrid_span_hits: int, rerank_span_hits: int) -> bool:
    """Keep the reranker only when it raises span hits. A tie is not a gain."""
    return rerank_span_hits > hybrid_span_hits
