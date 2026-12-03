"""数据访问层：MySQL 业务库 + Chroma 向量库。

设计原则：
- MySQL 负责结构化业务数据（学员/场景/会话/对话轮次/教练报告）
- Chroma 负责 RAG 向量检索
- 现有 SessionManager 仍管理 Agent 对话状态（JSON 文件），本层做双写持久化
- 所有 SQL 参数绑定，防注入
- 连接按需创建（pymysql 非线程安全，不共享连接）
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pymysql
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

MYSQL_CONFIG: dict[str, Any] = {
    "host": os.getenv("MYSQL_HOST", "localhost"),
    "port": int(os.getenv("MYSQL_PORT", "3306")),
    "user": os.getenv("MYSQL_USER", "lvadmin"),
    "password": os.getenv("MYSQL_PASSWORD", "LvTrain@2026"),
    "database": os.getenv("MYSQL_DATABASE", "lv_sales_training"),
    "charset": "utf8mb4",
    "autocommit": True,
}

CHROMA_PERSIST_DIR = PROJECT_ROOT / "data" / "chroma_db"
CHROMA_COLLECTION = "lv_sales_training_rag"

_chroma_client = None


def get_conn() -> pymysql.connections.Connection:
    """每次调用返回新连接；调用方负责 close（用 with 语句）。"""
    return pymysql.connect(**MYSQL_CONFIG)


# ---------------------------------------------------------------------------
# 学员
# ---------------------------------------------------------------------------

def upsert_trainee(name: str, class_name: str = "") -> dict:
    """创建或更新学员，返回含 trainee_id 的记录。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sales_trainees (name, class_name)
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE class_name = VALUES(class_name)
                """,
                (name, class_name or None),
            )
            cur.execute("SELECT * FROM sales_trainees WHERE name = %s", (name,))
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
    return dict(zip(cols, row)) if row else {}


def get_trainee(name: str) -> dict | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM sales_trainees WHERE name = %s", (name,))
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
    return dict(zip(cols, row)) if row else None


# ---------------------------------------------------------------------------
# 场景 / 客户人设
# ---------------------------------------------------------------------------

def list_scenarios() -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM scenarios WHERE is_active = 1 ORDER BY scenario_id")
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def get_scenario_from_db(scenario_id: str) -> dict | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT * FROM scenarios WHERE scenario_id = %s", (scenario_id,))
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
    return dict(zip(cols, row)) if row else None


def list_customer_profiles(scenario_id: str | None = None) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            if scenario_id:
                cur.execute(
                    "SELECT * FROM customer_profiles WHERE is_active = 1 AND scenario_id = %s",
                    (scenario_id,),
                )
            else:
                cur.execute("SELECT * FROM customer_profiles WHERE is_active = 1")
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# 会话 / 对话轮次
# ---------------------------------------------------------------------------

def create_session(
    trainee_id: int,
    scenario_id: str,
    customer_profile_id: str,
    attempt_no: int = 1,
) -> int:
    """创建训练会话，返回自增 session_id。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sessions
                  (trainee_id, scenario_id, customer_profile_id, attempt_no, started_at, status)
                VALUES (%s, %s, %s, %s, NOW(), 'active')
                """,
                (trainee_id, scenario_id, customer_profile_id, attempt_no),
            )
            return int(cur.lastrowid)


def next_attempt_no(trainee_id: int, scenario_id: str) -> int:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) + 1 AS n FROM sessions WHERE trainee_id = %s AND scenario_id = %s",
                (trainee_id, scenario_id),
            )
            return int(cur.fetchone()[0])


def save_turn(
    session_id: int,
    turn_index: int,
    sales_message: str,
    customer_message: str,
    state_before: str = "",
    state_after: str = "",
    emotion: str = "",
    revealed_info: str = "",
    objection: str = "",
    sales_signal: str = "",
) -> None:
    """保存一轮对话（幂等：同 session+turn_index 覆盖）。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO turns
                  (session_id, turn_index, sales_message, customer_message,
                   state_before, state_after, emotion, revealed_info, objection,
                   sales_signal, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON DUPLICATE KEY UPDATE
                  sales_message = VALUES(sales_message),
                  customer_message = VALUES(customer_message),
                  state_before = VALUES(state_before),
                  state_after = VALUES(state_after),
                  emotion = VALUES(emotion),
                  revealed_info = VALUES(revealed_info),
                  objection = VALUES(objection),
                  sales_signal = VALUES(sales_signal)
                """,
                (
                    session_id, turn_index, sales_message, customer_message,
                    state_before, state_after, emotion, revealed_info, objection,
                    sales_signal,
                ),
            )


def end_session(session_id: int, status: str = "completed") -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sessions SET status = %s, ended_at = NOW() WHERE session_id = %s",
                (status, session_id),
            )


def link_agent_session(db_session_id: int, agent_session_id: str) -> None:
    """在 agent_session_id 字段建立关联（若列不存在则静默跳过）。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    "UPDATE sessions SET agent_session_id = %s WHERE session_id = %s",
                    (agent_session_id, db_session_id),
                )
            except pymysql.MySQLError:
                pass  # 老库无此列时忽略


def list_sessions(limit: int = 50) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.*, t.name AS trainee_name
                FROM sessions s
                LEFT JOIN sales_trainees t ON t.trainee_id = s.trainee_id
                ORDER BY s.started_at DESC LIMIT %s
                """,
                (limit,),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def get_session(session_id: int) -> dict | None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT s.*, t.name AS trainee_name
                FROM sessions s
                LEFT JOIN sales_trainees t ON t.trainee_id = s.trainee_id
                WHERE s.session_id = %s
                """,
                (session_id,),
            )
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
    return dict(zip(cols, row)) if row else None


def get_turns(session_id: int) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM turns WHERE session_id = %s ORDER BY turn_index",
                (session_id,),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# 教练报告
# ---------------------------------------------------------------------------

def save_coach_report(
    session_id: int,
    trainee_id: int,
    scenario_id: str,
    report_text: str,
    total_score: float | None = None,
    dimension_scores: dict | None = None,
    report_type: str = "latest_with_growth",
    citations: str | None = None,
) -> int:
    """保存教练报告，返回 report_id。

    citations: 本次评估注入的知识库切片清单（JSON 字符串，见 backend/retrieval.py）。
    存它的目的不是展示，是让「报告里那句示范话术从哪来」可追溯——出了争议能查。
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO coach_reports
                  (trainee_id, scenario_id, session_id, report_type, total_score,
                   dimension_scores, markdown_report, citations, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW())
                """,
                (
                    trainee_id, scenario_id, session_id, report_type, total_score,
                    json.dumps(dimension_scores, ensure_ascii=False) if dimension_scores else None,
                    report_text,
                    citations,
                ),
            )
            return int(cur.lastrowid)


def get_reports(session_id: int | None = None, trainee_id: int | None = None) -> list[dict]:
    clauses, params = [], []
    if session_id is not None:
        clauses.append("session_id = %s")
        params.append(session_id)
    if trainee_id is not None:
        clauses.append("trainee_id = %s")
        params.append(trainee_id)
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM coach_reports{where} ORDER BY created_at DESC",
                tuple(params),
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


# ---------------------------------------------------------------------------
# Chroma 向量检索
# ---------------------------------------------------------------------------

def _get_chroma():
    global _chroma_client
    if _chroma_client is None:
        import chromadb

        _chroma_client = chromadb.PersistentClient(path=str(CHROMA_PERSIST_DIR))
    return _chroma_client


def vector_search(query: str, n_results: int = 5) -> list[dict]:
    """用离线哈希 embedding 检索（无需外部服务/模型下载）。

    知识库已统一为哈希 embedding（见 backend/embedding.py）。
    若将来切换到 Ollama 等语义 embedding，需同时重建整库。
    """
    from .embedding import embed_text

    col = _get_chroma().get_collection(CHROMA_COLLECTION)
    results = col.query(query_embeddings=[embed_text(query)], n_results=n_results)
    hits = []
    for i, cid in enumerate(results["ids"][0]):
        hits.append({
            "id": cid,
            "document": results["documents"][0][i],
            "metadata": results["metadatas"][0][i],
            "distance": results["distances"][0][i],
        })
    return hits


def vector_search_by_embedding(embedding: list[float], n_results: int = 5) -> list[dict]:
    """用外部传入的向量检索（需与知识库同为哈希 embedding，1024 维）。"""
    from .embedding import VECTOR_DIM

    if len(embedding) != VECTOR_DIM:
        raise ValueError(f"embedding 维度应为 {VECTOR_DIM}，实际 {len(embedding)}")
    col = _get_chroma().get_collection(CHROMA_COLLECTION)
    results = col.query(query_embeddings=[embedding], n_results=n_results)
    hits = []
    for i, cid in enumerate(results["ids"][0]):
        hits.append({
            "id": cid,
            "document": results["documents"][0][i],
            "metadata": results["metadatas"][0][i],
            "distance": results["distances"][0][i],
        })
    return hits


def vector_stats() -> dict:
    col = _get_chroma().get_collection(CHROMA_COLLECTION)
    return {"collection": CHROMA_COLLECTION, "count": col.count()}
