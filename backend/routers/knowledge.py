"""知识库检索路由：基于 Chroma 的 LV 销售培训 RAG。

GET  /api/knowledge/stats        向量库统计
POST /api/knowledge/search       语义检索
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import database as db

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
    """语义检索 LV 销售培训知识库。"""
    try:
        if req.embedding:
            if len(req.embedding) != 1024:
                raise HTTPException(
                    status_code=400,
                    detail=f"embedding 维度应为 1024，实际 {len(req.embedding)}",
                )
            hits = db.vector_search_by_embedding(req.embedding, n_results=req.top_k)
        else:
            hits = db.vector_search(req.query, n_results=req.top_k)
        return {"query": req.query, "results": hits}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"检索失败：{exc}")
