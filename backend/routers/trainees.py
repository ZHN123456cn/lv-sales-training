"""学员列表路由。

GET /api/trainees            学员列表（含训练概况）
GET /api/trainees/classes    班级列表（供筛选）

为什么单独一个 router 而不是塞进 sessions：
    学员是**跨会话**的实体，一个学员有多场演练、多份报告。
    放在 /api/sessions 下面会让人误以为"学员是会话的附属品"，
    而且 sessions 路由里已经有 /{session_id} 这种通配路径，
    再加 /trainees 容易和路径参数撞车。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from .. import database as db

router = APIRouter(prefix="/api/trainees", tags=["trainees"])


@router.get("")
async def list_trainees(
    class_name: str = Query("", description="按班级筛选，空 = 全部"),
    keyword: str = Query("", description="按姓名或学号模糊匹配"),
    limit: int = Query(200, ge=1, le=1000),
):
    """学员列表 + 训练概况。

    每行带：场次 / 完成数 / 进行中 / 报告数 / 最近得分 / 最近练习时间。
    前端列表页靠这些字段排序和展示，不需要再逐个调 /reports。
    """
    try:
        rows = db.list_trainees(limit=limit, class_name=class_name, keyword=keyword)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"读取学员列表失败：{exc}")
    return {"trainees": rows, "total": len(rows)}


@router.get("/classes")
async def list_classes():
    """班级列表（含人数）。class_name 为空串表示"未分班"。"""
    try:
        rows = db.list_classes()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=f"读取班级列表失败：{exc}")
    return {"classes": rows}
