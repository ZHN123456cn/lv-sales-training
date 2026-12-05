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

import math
import re
import struct
import threading
from collections import Counter

import numpy as np

from . import database as db
from .embedding import VECTOR_DIM, embed_text, tokenize

_lock = threading.RLock()
_state: dict = {
    "ids": [], "docs": [], "meta": [], "mat": None, "count": 0,
    # 词法通道：倒排索引 + 文档长度 + 平均长度（BM25 用）
    "lex": {}, "doc_len": [], "avg_len": 0.0,
    # 标题 token 集合：专名通道用它判断「专名是否出现在标题里」
    "head_tokens": [],
}


def _unpack(blob: bytes) -> np.ndarray:
    n = len(blob) // 4
    return np.array(struct.unpack(f"<{n}f", blob), dtype=np.float32)


def _load() -> None:
    rows = db.list_rag_chunks()
    ids, docs, meta, vecs = [], [], [], []
    lex: dict[str, list[int]] = {}
    doc_len: list[int] = []
    head_tokens: list[set[str]] = []
    for r in rows:
        vec = _unpack(r["vector"])
        if vec.shape[0] != VECTOR_DIM:
            # 维度不符说明库是旧 embedding 的产物，宁可跳过也不能混算
            continue
        ids.append(r["chunk_id"])
        # 词法匹配的文本 = 正文 + 标题路径（产品名在 heading 里，
        # 正文里也重复出现，两边都算才能命中"Capucines 这款有什么特别"
        # 这类查询）。
        text = f"{r.get('heading_path') or ''}\n{r.get('content') or ''}"
        head_tokens.append(set(tokenize(r.get("heading_path") or "")))
        docs.append(r["content"])
        meta.append({
            "source_path": r.get("source_path") or "",
            "title": r.get("title") or "",
            "heading_path": r.get("heading_path") or "",
            "category": r.get("category") or "",
            "document_id": r.get("document_id") or "",
        })
        vecs.append(vec)
        # 倒排索引：token -> 命中的文档下标
        toks = set(tokenize(text))
        doc_len.append(len(toks))
        for t in toks:
            lex.setdefault(t, []).append(len(ids) - 1)
    mat = np.vstack(vecs).astype(np.float32) if vecs else None
    if mat is not None:
        # 行归一化后，余弦相似度 = 点积，省掉每次查询的模长计算
        norms = np.linalg.norm(mat, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        mat = mat / norms
    avg_len = (sum(doc_len) / len(doc_len)) if doc_len else 0.0
    _state.update({
        "ids": ids, "docs": docs, "meta": meta, "mat": mat, "count": len(ids),
        "lex": lex, "doc_len": doc_len, "avg_len": avg_len,
        "head_tokens": head_tokens,
    })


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


# BM25 参数。k1 控制词频饱和（1.2 是 Lucene 经典值），b 控制
# 文档长度归一化（0.75 是经验值）。这两个值与 BM25 的原始论文一致，
# 不需要按本项目的语料重新调——语料只有 56 条，参数敏感性很低。
BM25_K1 = 1.2
BM25_B = 0.75

# 专名通道参数。
#
# 为什么需要一条「专名通道」：
#     向量通道是字符 n-gram 哈希向量，不是语义模型。查询里判别力最强的
#     词往往是专有名词（Capucines / Neverfull / Speedy），但它只占整句的
#     一小部分，被其余词稀释后余弦只剩 0.03-0.08，永远过不了 0.20 的阈值。
#     实测评测集里 5 条漏召有 3 条是这种情况（#11/#12/#13）。
#
# 准入条件（三条同时满足，缺一不可）：
#     1. token 全部由拉丁字母/数字组成（中文 bigram 碎片不算专名）
#     2. 该 token 的文档频率 df <= STRONG_DF_MAX（太常见就没有区分度）
#     3. 该 token 出现在切片的标题里（正文里顺带提一句不算命中）
#
# 第 3 条最关键：知识库的产品条目本身就是标题（如「2.7 Capucines」），
# 标题命中说明这条切片就是这个产品的正式章节；而「4.7 老客户升级」正文里
# 提到 Capucines 只是顺带引用，注入进去是噪声。
STRONG_DF_MAX = 15

# 专名出现在标题里时给的额外权重（IDF 的倍数）。
HEADING_BONUS = 1.0

_LATIN_TOKEN = re.compile(r"^[a-z0-9]+$")


def search_strong(query: str, n_results: int = 8) -> list[dict]:
    """专名通道：命中「标题里含专名 token」的切片。

    返回结构与 search_by_embedding 一致，额外带：
      - lexical_score : 专名命中强度（IDF 加权）
      - lexical_terms : 命中的专名
      - strong        : 恒为 True，上层据此认定它可以绕过余弦阈值

    这条通道的语义和 BM25 通道不同：它回答的是
    「用户点名了一个具体的东西，知识库里有没有对应的正式章节」，
    而不是「哪些词重合得多」。正因为语义明确，它可以承担
    「绕过阈值」的准入判断（见 retrieval.py）。
    """
    q = query.strip()
    if not q:
        return []
    with _lock:
        if _state["mat"] is None:
            _load()
        lex = _state["lex"]
        ids = _state["ids"]
        docs = _state["docs"]
        meta = _state["meta"]
        doc_len = _state["doc_len"]
        head_tokens = _state["head_tokens"]
        mat = _state["mat"]

    if not lex or not ids:
        return []

    n_docs = len(ids)
    strong_terms = [
        t for t in set(tokenize(q))
        if _LATIN_TOKEN.match(t) and 0 < len(lex.get(t, ())) <= STRONG_DF_MAX
    ]
    if not strong_terms:
        return []

    scores: dict[int, float] = {}
    hit_terms: dict[int, list[str]] = {}
    for term in strong_terms:
        posting = lex.get(term) or []
        df = len(posting)
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        for idx in posting:
            # 准入条件 3：专名必须出现在标题里
            if term not in (head_tokens[idx] if idx < len(head_tokens) else set()):
                continue
            scores[idx] = scores.get(idx, 0.0) + idf * (1.0 + HEADING_BONUS)
            hit_terms.setdefault(idx, []).append(term)

    if not scores:
        return []

    # 带上余弦相似度，让上层拿到的 score 仍是统一的相似度口径。
    # 专名命中往往余弦很低（0.03-0.08），但那是"精确命中"的副产品，
    # 不是"不相关"——真正的强弱由 rrf_score 表达。
    q_vec = np.asarray(embed_text(q), dtype=np.float32)
    q_norm = float(np.linalg.norm(q_vec))
    if q_norm:
        q_vec = q_vec / q_norm

    # 排序：专名强度 > 切片短优先 > 文档序。
    # 「短优先」的理由：用户点名一个产品时，最贴切的是该产品的正式章节，
    # 通常比同名的扩展章节（如「2.4 Speedy P9 工艺与价值塑造重点款」）更聚焦。
    ranked = sorted(
        scores.items(),
        key=lambda kv: (-kv[1], doc_len[kv[0]] if kv[0] < len(doc_len) else 0, kv[0]),
    )
    k = min(max(n_results, 1), len(ranked))
    out: list[dict] = []
    for idx, raw in ranked[:k]:
        cos = float(mat[idx] @ q_vec) if mat is not None and q_norm else 0.0
        out.append({
            "id": ids[idx],
            "document": docs[idx],
            "metadata": meta[idx],
            "distance": 1.0 - cos,
            "lexical_score": float(raw),
            "lexical_terms": hit_terms.get(idx, []),
            "strong": True,
        })
    return out


def search_lexical(query: str, n_results: int = 5) -> list[dict]:
    """BM25 词法检索，返回与 search_by_embedding 相同的结构。

    为什么需要这条通道：
        向量通道用的是字符 n-gram 哈希向量（见 backend/embedding.py），
        它**不是语义模型**——"Capucines 这款包有什么特别之处"这种查询里
        真正有判别力的词是"Capucines"，但它只占整句的一小部分，
        哈希向量会被其余词稀释，正确切片掉到第 3-4 位甚至完全漏掉。
        实测 20 条评测题里，纯向量漏了 5 条（#11/#12/#13/#16/#19），
        全部是"具体产品名 + 属性"的问法。
        词法通道按 token 精确匹配，产品名一命中就能把对应切片顶上来。

    两通道互补：向量管"说法不同但意思相近"，词法管"专有名词精确命中"。
    """
    if not query or not query.strip():
        return []
    with _lock:
        if _state["mat"] is None:
            _load()
        lex = _state["lex"]
        ids = _state["ids"]
        docs = _state["docs"]
        meta = _state["meta"]
        doc_len = _state["doc_len"]
        avg_len = _state["avg_len"]

    if not lex or not ids:
        return []

    q_tokens = tokenize(query.strip())
    if not q_tokens:
        return []

    n_docs = len(ids)
    scores: dict[int, float] = {}
    hit_terms: dict[int, list[str]] = {}
    # query 里的重复 token 不重复加权：同一个词出现两次不代表更重要。
    for term in set(q_tokens):
        posting = lex.get(term)
        if not posting:
            continue
        df = len(posting)
        # BM25 的 IDF：稀有词权重更高。df 超过一半时该词几乎无区分度，
        # 用平滑避免负分（Robertson/Sparck-Jones IDF + 1）。
        idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
        for idx in posting:
            tf = 1.0
            dl = doc_len[idx] or 1
            denom = tf + BM25_K1 * (1 - BM25_B + BM25_B * dl / (avg_len or 1))
            scores[idx] = scores.get(idx, 0.0) + idf * (tf * (BM25_K1 + 1)) / denom
            hit_terms.setdefault(idx, []).append(term)

    if not scores:
        return []

    k = min(max(n_results, 1), len(scores))
    top = sorted(scores.items(), key=lambda kv: -kv[1])[:k]
    # BM25 分数没有上界，这里**不做相对归一化**。
    #
    # 为什么不能归一化：归一化会让"本次查询的第一名"永远是 1.0，
    # 于是任何查询（包括"你们支持数字人民币吗"这种覆盖外问题）
    # 都有切片拿满分——阈值就形同虚设。实测归一化后覆盖外漏放从 0/4
    # 变成 4/4。
    #
    # BM25 的原始分是**绝对**量：命中稀有词越多、分越高。
    # 用绝对分做阈值（见 retrieval.LEXICAL_MIN_SCORE）才有意义。
    # 这里把 distance 设成 1 - 归一化前的相对强度，仅用于**排序**，
    # 真正的过滤在 retrieval 层按绝对 BM25 分做。
    out: list[dict] = []
    for idx, raw in top:
        out.append({
            "id": ids[idx],
            "document": docs[idx],
            "metadata": meta[idx],
            "lexical_score": float(raw),
            "lexical_terms": hit_terms.get(idx, []),
        })
    return out
