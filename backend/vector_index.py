"""知识切片的内存精确向量索引。

为什么不用 Chroma 查询：
    chromadb 1.5.9 的 Rust 绑定在本机 Python 3.12.4 上会直接段错误
    （新建空库、add、query 全部复现，进程无声消失）。健康检查已改成只读
    元数据，但评估时 `col.query()` 在热路径上，仍会把整个后端打死。

替换方案：
    切片与向量落在 MySQL `rag_chunks`，启动后一次性载入内存，
    用 numpy 做精确余弦。56 条 × 1024 维的规模下，精确检索比 ANN 更准、
    单次耗时在毫秒级，也不需要任何原生扩展。

一致性：
    所有向量与 `backend.embedding` 同源。换 embedding 实现后必须
    跑 `python backend/scripts/migrate_rag_chunks.py --rebuild` 重算，
    否则查询向量与库内向量不在同一空间，分数会全部失真。
"""
from __future__ import annotations

import struct
import threading

import numpy as np

from . import database as db
from .embedding import VECTOR_DIM, embed_text

_lock = threading.RLock()
_state: dict = {"ids": [], "docs": [], "meta": [], "mat": None, "count": 0}


def _unpack(blob: bytes) -> np.ndarray:
    n = len(blob) // 4
    return np.array(struct.unpack(f"<{n}f", blob), dtype=np.float32)


def _load() -> None:
    rows = db.list_rag_chunks()
    ids, docs, meta, vecs = [], [], [], []
    for r in rows:
        vec = _unpack(r["vector"])
        if vec.shape[0] != VECTOR_DIM:
            # 维度不符说明库是旧 embedding 的产物，宁可跳过也不能混算
            continue
        ids.append(r["chunk_id"])
        docs.append(r["content"])
        meta.append({
            "source_path": r.get("source_path") or "",
            "title": r.get("title") or "",
            "heading_path": r.get("heading_path") or "",
            "category": r.get("category") or "",
            "document_id": r.get("document_id") or "",
        })
        vecs.append(vec)
    mat = np.vstack(vecs).astype(np.float32) if vecs else None
    if mat is not None:
        # 行归一化后，余弦相似度 = 点积，省掉每次查询的模长计算
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        mat = mat / norms
    _state.update({"ids": ids, "docs": docs, "meta": meta, "mat": mat, "count": len(ids)})


def refresh() -> int:
    with _lock:
        _load()
        return _state["count"]


def count() -> int:
    with _lock:
        if _state["mat"] is None:
            _load()
        return _state["count"]


def search_by_embedding(embedding: list[float], n_results: int = 5) -> list[dict]:
    """精确余弦检索，返回结构与旧 Chroma 查询一致（distance = 1 - cos）。"""
    if len(embedding) != VECTOR_DIM:
        raise ValueError(f"embedding 维度应为 {VECTOR_DIM}，实际 {len(embedding)}")
    with _lock:
        if _state["mat"] is None:
            _load()
        mat = _state["mat"]
        ids, docs, meta = _state["ids"], _state["docs"], _state["meta"]
    if mat is None or not ids:
        return []

    q = np.asarray(embedding, dtype=np.float32)
    n = float(np.linalg.norm(q))
    if n == 0:
        return []
    q = q / n
    sims = mat @ q
    k = min(max(n_results, 1), len(ids))
    # argpartition 取 top-k 后再排序，避免全量排序（规模大时才有差别，先按对的写）
    idx = np.argpartition(-sims, k - 1)[:k]
    idx = idx[np.argsort(-sims[idx])]
    return [
        {
            "id": ids[i],
            "document": docs[i],
            "metadata": meta[i],
            "distance": float(1.0 - sims[i]),
        }
        for i in idx
    ]


def search(query: str, n_results: int = 5) -> list[dict]:
    return search_by_embedding(embed_text(query), n_results=n_results)
