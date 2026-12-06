"""知识库检索路由：基于 Chroma 的 LV 销售培训 RAG。

GET  /api/knowledge/stats        向量库统计
POST /api/knowledge/search       语义检索
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import database as db
from ..retrieval import BRAND_CATEGORIES, search as hybrid_search

router = APIRouter(prefix="/api/knowledge", tags=["knowledge"])


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, description="检索问题")
    embedding: list[float] | None = Field(
        None, description="可选：外部 embedding 向量（1024维）。不传则用 Chroma 默认 embedding"
    )
    top_k: int = Field(5, ge=1, le=20, description="返回条数")


@router.get("/stats")
async def knowledge_stats():
    """向量库统计信息。"""
    try:
        return db.vector_stats()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"向量库不可用：{exc}")


@router.post("/search")
async def knowledge_search(req: SearchRequest):
    """语义检索 LV 销售培训知识库。

    走混合召回（向量 + 专名 + BM25，RRF 融合），和评价链路用的是同一个
    检索器。原先这里只走纯向量，而向量通道是字符 n-gram 哈希、不是语义
    模型：点名具体产品时（"Capucines 的小号容量是多少"）专名会被整句稀释，
    余弦只剩 0.03-0.08，Capucines 的切片根本进不了 top5。

    只返回品牌知识（category=luxury_sales）。库里还有 3 条 category=general
    的教练方法论文档（评分维度、证据要求、话术改写范例），对"查 LV 产品知识"
    这个用途是纯噪声，而且评语里出现"资料[1] = 话术改写范例"会让人误以为
    它是品牌事实。
    """
    try:
        if req.embedding:
            if len(req.embedding) != 1024:
                raise HTTPException(
                    status_code=400,
                    detail=f"embedding 维度应为 1024，实际 {len(req.embedding)}",
                )
            hits = db.vector_search_by_embedding(req.embedding, n_results=req.top_k)
            results = [_normalize(h) for h in hits]
        else:
            hits = hybrid_search(
                req.query, top_k=req.top_k, categories=BRAND_CATEGORIES
            )
            results = [_normalize(h) for h in hits]
        return {"query": req.query, "results": results}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"检索失败：{exc}")


def _normalize(hit: dict) -> dict:
    """把两种命中结构抹平成同一个形状。

    纯向量通道返回 {id, document, metadata, distance}，混合召回返回
    {id, heading, content, source, category, score, rrf_score}。
    对外统一给 id/heading/content/score/distance，前端拿哪条都不会缺字段。
    """
    meta = hit.get("metadata") or {}
    score = hit.get("score")
    if score is None:
        distance = hit.get("distance")
        score = (1.0 - distance) if distance is not None else None
    distance = hit.get("distance")
    if distance is None and score is not None:
        distance = 1.0 - score
    return {
        "id": hit.get("id"),
        "heading": hit.get("heading") or meta.get("heading_path") or hit.get("source") or "",
        "content": hit.get("content") or hit.get("document") or "",
        "source": hit.get("source") or meta.get("source") or "",
        "category": hit.get("category") or meta.get("category") or "",
        "score": score,
        "distance": distance,
        "rrf_score": hit.get("rrf_score"),
    }
