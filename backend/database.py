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

def upsert_trainee(
    name: str,
    student_id: str = "",
    class_name: str = "",
) -> dict:
    """创建或更新学员，返回含 trainee_id 的记录。

    created_at 必须显式写入：该列没有默认值，此前只在 INSERT 里省略，
    导致 18/20 个学员的创建时间为 NULL，无法按时间做统计。

    student_id 与 class_name 是两个字段。此前表里没有 student_id 列，
    学号被塞进 class_name，导致班级字段里躺的是学号，也无法按学号检索。
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO sales_trainees (name, student_id, class_name, created_at)
                VALUES (%s, %s, %s, NOW())
                ON DUPLICATE KEY UPDATE
                  student_id = COALESCE(VALUES(student_id), student_id),
                  class_name = COALESCE(VALUES(class_name), class_name),
                  created_at = COALESCE(created_at, NOW())
                """,
                (name, student_id or None, class_name or None),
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
                SELECT s.*, t.name AS trainee_name, t.student_id AS student_id,
                       t.class_name AS class_name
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

    实际检索走 backend/vector_index.py 的内存精确索引：切片与向量存放在
    MySQL rag_chunks 表。不再调用 Chroma 原生查询——chromadb 1.5.9 的
    Rust 绑定在本机 Python 3.12 上会段错误，把整个后端进程带走。
    """
    from . import vector_index

    return vector_index.search(query, n_results=n_results)


def vector_search_by_embedding(embedding: list[float], n_results: int = 5) -> list[dict]:
    """用外部传入的向量检索（需与知识库同为哈希 embedding，1024 维）。"""
    from . import vector_index

    return vector_index.search_by_embedding(embedding, n_results=n_results)


def vector_stats() -> dict:
    """知识库统计（只读 MySQL，不触碰 Chroma 原生库）。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM rag_chunks")
            n = int(cur.fetchone()[0])
    return {"collection": CHROMA_COLLECTION, "count": n, "backend": "mysql+memory"}


def list_rag_chunks() -> list[dict]:
    """读取全部切片（含 float32 向量字节串），供内存索引加载。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT chunk_id, source_path, title, heading_path, category,
                       document_id, content, vector, embedding_model
                FROM rag_chunks
                """
            )
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in rows]
