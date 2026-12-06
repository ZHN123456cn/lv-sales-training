"""
FastAPI 应用入口。

启动方式：
  cd "f:\\lv销售培训 - 副本"
  uvicorn backend.main:app --reload --port 8000

或使用启动脚本：
  python run_backend.py
"""

from __future__ import annotations

import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse

from . import single_instance
from .core.agent_manager import AgentManager
from .routers import agents, chat, knowledge, sessions, tools, trainees, training

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
LOCK_PATH = DATA_DIR / ".backend.lock"


@asynccontextmanager
async def lifespan(app: FastAPI):
    """应用生命周期：启动时初始化 AgentManager，关闭时清理资源。"""
    # 启动前先抢数据目录的所有权。抢不到说明已有后端在跑：
    # 两个进程共写会话 JSON / 知识库目录会互相覆盖，
    # 且旧版本曾因此把 Chroma 索引写坏，只能从源头禁止。
    if not single_instance.acquire(LOCK_PATH):
        raise RuntimeError(
            f"另一个后端实例正在运行（锁文件记录的 pid={single_instance.holder_pid(LOCK_PATH)}）。"
            "两个进程会同时写会话文件与知识库目录，请先停掉旧进程再启动。"
        )
    manager = AgentManager.get_instance()
    app.state.agent_manager = manager
    try:
        yield
    finally:
        # 关闭
        manager.close_all_loops()
        single_instance.release()


app = FastAPI(
    title="LV 销售培训 Agent API",
    description="基于 ReAct Agent 的 LV 销售培训系统后端 API",
    version="0.1.0",
    lifespan=lifespan,
)

# ---------------------------------------------------------------------------
# CORS：允许前端开发服务器跨域访问
# ---------------------------------------------------------------------------
cors_origins = os.environ.get(
    "CORS_ORIGINS",
    "http://localhost:5173,http://127.0.0.1:5173",
).split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ---------------------------------------------------------------------------
# 注册路由
# ---------------------------------------------------------------------------
app.include_router(chat.router)
app.include_router(sessions.router)
app.include_router(agents.router)
app.include_router(tools.router)
app.include_router(training.router)
app.include_router(knowledge.router)
app.include_router(trainees.router)


@app.get("/api/health")
async def health():
    """轻量健康检查：MySQL 实探 + 知识库切片数。

    知识库统计只查 MySQL rag_chunks 一行 COUNT，不触碰 chromadb：
    后者在本机会段错误（Rust 绑定与 Python 3.12 不兼容），
    而前端会轮询这个接口，绝不能把会崩的原生库放进探活路径。
    """
    from . import database as db

    result = {"status": "ok", "service": "lv-sales-training-agent"}
    try:
        with db.get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        result["mysql"] = "ok"
    except Exception as exc:  # noqa: BLE001
        result["mysql"] = f"error: {exc}"
        result["status"] = "degraded"

    try:
        result["knowledge"] = db.vector_stats()
    except Exception as exc:  # noqa: BLE001
        result["knowledge"] = f"error: {exc}"
        result["status"] = "degraded"
    return result


@app.get("/api/health/knowledge")
async def health_knowledge():
    """知识库深检：真正载入索引并跑一次检索。

    只给运维/自检用，**不要**挂到前端轮询上：载入 56 条向量虽快，
    但探活接口应当只回答"活着吗"，不承担业务自检。
    """
    from . import vector_index

    try:
        n = vector_index.refresh()
        hits = vector_index.search("价格异议怎么处理", n_results=1)
        return {
            "status": "ok",
            "chunks": n,
            "probe_hit": hits[0]["metadata"].get("heading_path") if hits else None,
            "probe_score": round(1 - hits[0]["distance"], 4) if hits else None,
        }
    except Exception as exc:  # noqa: BLE001
        return {"status": "degraded", "error": str(exc)}


# ---------------------------------------------------------------------------
# 生产环境：挂载前端静态文件（frontend/dist）
# ---------------------------------------------------------------------------
_frontend_dist = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if _frontend_dist.is_dir():
    app.mount("/assets", StaticFiles(directory=_frontend_dist / "assets"), name="assets")

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        """SPA 回退：所有非 API 路由返回 index.html。"""
        # API 路由不走这里（已被前面的路由匹配）
        file_path = _frontend_dist / full_path
        if full_path and file_path.is_file():
            return FileResponse(file_path)
        return FileResponse(_frontend_dist / "index.html")
