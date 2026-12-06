"""数据访问层：MySQL 业务库 + 知识库切片。

设计原则：
- MySQL 负责结构化业务数据（学员/场景/会话/对话轮次/教练报告）
- MySQL 同时保存 RAG 切片与向量（rag_chunks），检索由 vector_index 在内存完成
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

# 知识库集合标识。名字沿用旧 Chroma 集合名，便于和历史数据/报告对照，
# 但它现在只是 rag_chunks 的逻辑命名，不再对应任何 Chroma 集合。
KB_COLLECTION = "lv_sales_training_rag"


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


def list_trainees(
    limit: int = 200,
    class_name: str = "",
    keyword: str = "",
) -> list[dict]:
    """列出学员及其训练概况（场次 / 完成数 / 报告数 / 最近得分 / 最近练习时间）。

    为什么要聚合而不是只 SELECT *：
        学员列表真正要回答的是"这个人练了几场、练得怎么样、最近一次是什么时候"。
        让前端拿 45 个学员再各自调一次 /reports 是 N+1，既慢又容易漏。
        这里用两个聚合子查询 + 一次回表拿最新报告，一次算完。

    class_name 为空 = 全部班级；keyword 同时匹配姓名与学号。
    """
    where: list[str] = []
    params: list[Any] = []
    if class_name:
        where.append("t.class_name = %s")
        params.append(class_name)
    if keyword:
        where.append("(t.name LIKE %s OR t.student_id LIKE %s)")
        params.extend([f"%{keyword}%", f"%{keyword}%"])
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    sql = f"""
        SELECT
          t.trainee_id,
          t.name,
          t.student_id,
          t.class_name,
          t.created_at,
          COALESCE(s.session_count, 0)   AS session_count,
          CAST(COALESCE(s.completed_count, 0) AS SIGNED) AS completed_count,
          CAST(COALESCE(s.active_count, 0) AS SIGNED)    AS active_count,
          s.last_started_at,
          COALESCE(r.report_count, 0)    AS report_count,
          lr.total_score                 AS latest_score,
          lr.report_id                   AS latest_report_id,
          lr.created_at                  AS latest_report_at
        FROM sales_trainees t
        LEFT JOIN (
          SELECT trainee_id,
                 COUNT(*)                    AS session_count,
                 SUM(status = 'completed')   AS completed_count,
                 SUM(status = 'active')      AS active_count,
                 MAX(started_at)             AS last_started_at
          FROM sessions
          GROUP BY trainee_id
        ) s ON s.trainee_id = t.trainee_id
        LEFT JOIN (
          SELECT trainee_id,
                 COUNT(*)       AS report_count,
                 MAX(report_id) AS latest_report_id
          FROM coach_reports
          GROUP BY trainee_id
        ) r ON r.trainee_id = t.trainee_id
        LEFT JOIN coach_reports lr ON lr.report_id = r.latest_report_id
        {where_sql}
        ORDER BY COALESCE(s.last_started_at, t.created_at) DESC, t.trainee_id DESC
        LIMIT %s
    """
    params.append(int(limit))

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


def list_classes() -> list[dict]:
    """列出班级及其人数，供学员列表的班级筛选用。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                  COALESCE(NULLIF(class_name, ''), '') AS class_name,
                  COUNT(*) AS trainee_count
                FROM sales_trainees
                GROUP BY COALESCE(NULLIF(class_name, ''), '')
                ORDER BY trainee_count DESC, class_name
                """
            )
            cols = [d[0] for d in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]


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


def get_customer_profile(scenario_id: str) -> dict | None:
    """按场景取当前生效的客户画像，取不到返回 None。

    为什么要专门一个"取不到就返回 None"的函数：
        画像表里曾经有 3 条人设，绑的是 first_visit_needs / gift_recommendation /
        price_objection_value 这三个**历史**场景 ID，而生产用的 5 个内置场景
        ID（first_time 等）一条画像都没有。于是 list_customer_profiles() 对内置
        场景永远返回空列表，路由只好回退成 scenario.id 伪造一个"画像 ID"。
        这里保持"取不到就是 None"，让调用方能明确区分"没有画像"和"画像为空"，
        而不是悄悄编一个假的出来。
    """
    if not scenario_id:
        return None
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM customer_profiles "
                "WHERE is_active = 1 AND scenario_id = %s "
                "ORDER BY customer_profile_id LIMIT 1",
                (scenario_id,),
            )
            row = cur.fetchone()
            cols = [d[0] for d in cur.description]
    return dict(zip(cols, row)) if row else None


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
    state_source: str = "",
    emotion: str = "",
    revealed_info: str = "",
    objection: str = "",
    sales_signal: str = "",
) -> None:
    """保存一轮对话（幂等：同 session+turn_index 覆盖）。

    空串统一落成 NULL：
        此前 state_before 写 NULL、objection 却写 ''，同一列语义两种表示，
        统计"标签缺失率"时 `objection=''` 和 `objection IS NULL` 得算成两拨人。
        "模型没说"只有一种含义，就该只有一种存储形式。

    state_source 记录 state_after 的来源（见 routers/chat.derive_customer_state）：
        model    模型输出了 [state:xxx]
        derived  后端按本轮证据推导
        carried  无新证据，沿用上一轮
        NULL     既无证据也无上一轮
    有了它，"模型遵从率"= state_source='model' 的占比，状态覆盖率则是
    state_after IS NOT NULL 的占比，两个指标不再互相污染。
    """
    def _none_if_empty(value: str | None) -> str | None:
        text = "" if value is None else str(value).strip()
        return text or None

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO turns
                  (session_id, turn_index, sales_message, customer_message,
                   state_before, state_after, state_source, emotion, revealed_info,
                   objection, sales_signal, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                ON DUPLICATE KEY UPDATE
                  sales_message = VALUES(sales_message),
                  customer_message = VALUES(customer_message),
                  state_before = VALUES(state_before),
                  state_after = VALUES(state_after),
                  state_source = VALUES(state_source),
                  emotion = VALUES(emotion),
                  revealed_info = VALUES(revealed_info),
                  objection = VALUES(objection),
                  sales_signal = VALUES(sales_signal)
                """,
                (
                    session_id, turn_index, sales_message, customer_message,
                    _none_if_empty(state_before), _none_if_empty(state_after),
                    _none_if_empty(state_source),
                    _none_if_empty(emotion), _none_if_empty(revealed_info),
                    _none_if_empty(objection), _none_if_empty(sales_signal),
                ),
            )


def end_session(session_id: int, status: str = "completed") -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE sessions SET status = %s, ended_at = NOW() WHERE session_id = %s",
                (status, session_id),
            )


def expire_stale_sessions(max_age_minutes: int = 360) -> int:
    """把超时仍未收尾的 active 会话标为 aborted，返回收尾条数。

    为什么需要：
        页面关掉、浏览器崩溃、用户点完开场就走了——sessions 就永远停在 active。
        实测库里 active 积了 11 场，最老的已经 25 小时。列表里学员分不清
        "我到底练完没有"，统计也失真。

    阈值为什么是小时级而不是分钟级：
        一场演练本来就该在几分钟内结束，但 provider 抖动时单轮对话能到 150s，
        整套下来可能十几分钟。阈值太短会把正在进行的演练误杀。
    """
    if max_age_minutes <= 0:
        return 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE sessions
                SET status = 'aborted', ended_at = NOW()
                WHERE status = 'active'
                  AND started_at < NOW() - INTERVAL %s MINUTE
                """,
                (max_age_minutes,),
            )
            return int(cur.rowcount)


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
    structured: dict | None = None,
) -> int:
    """保存教练报告，返回 report_id。

    citations: 本次评估注入的知识库切片清单（JSON 字符串，见 backend/retrieval.py）。
    存它的目的不是展示，是让「报告里那句示范话术从哪来」可追溯——出了争议能查。

    structured: report_parser.parse_report() 的产物（strengths / weaknesses /
    evidence_quotes / rewrite_suggestions / growth_summary）。不传则对应列留 NULL，
    表示"没解析"而不是"解析为空"，两者在排查时含义不同。
    """
    structured = structured or {}
    strengths = structured.get("strengths")
    weaknesses = structured.get("weaknesses")
    evidence = structured.get("evidence_quotes")
    rewrites = structured.get("rewrite_suggestions")
    summary = structured.get("growth_summary") or None
    if dimension_scores is None:
        dimension_scores = structured.get("dimension_scores") or None

    def _json(value):
        return json.dumps(value, ensure_ascii=False) if value else None

    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO coach_reports
                  (trainee_id, scenario_id, session_id, report_type, total_score,
                   dimension_scores, strengths, weaknesses, evidence_quotes,
                   rewrite_suggestions, growth_summary, markdown_report, citations,
                   created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
                """,
                (
                    trainee_id, scenario_id, session_id, report_type, total_score,
                    _json(dimension_scores), _json(strengths), _json(weaknesses),
                    _json(evidence), _json(rewrites), summary,
                    report_text, citations,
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
# 知识库检索（MySQL 存切片 + 内存精确余弦，见 backend/vector_index.py）
# ---------------------------------------------------------------------------

def vector_search(query: str, n_results: int = 5) -> list[dict]:
    """用离线哈希 embedding 检索（无需外部服务/模型下载）。

    检索走 backend/vector_index.py 的内存精确索引：切片与向量存放在
    MySQL rag_chunks 表。此前依赖 Chroma，但其原生查询在本机必崩
    （见 data/_archive/README.md），已整体替换。
    """
    from . import vector_index

    return vector_index.search(query, n_results=n_results)


def vector_search_by_embedding(embedding: list[float], n_results: int = 5) -> list[dict]:
    """用外部传入的向量检索（需与知识库同为哈希 embedding，1024 维）。"""
    from . import vector_index

    return vector_index.search_by_embedding(embedding, n_results=n_results)


def lexical_search(query: str, n_results: int = 5) -> list[dict]:
    """词法检索（BM25）。与 vector_search 同结构，供混合召回融合用。

    为什么要有这条通道：向量通道是字符 n-gram 哈希向量，不是语义模型，
    专有名词（Capucines / Neverfull / Speedy）这类判别力最强的词会被
    整句稀释。实测纯向量在 20 条评测题上漏了 5 条，全是"产品名+属性"问法。
    """
    from . import vector_index

    return vector_index.search_lexical(query, n_results=n_results)


def strong_search(query: str, n_results: int = 8) -> list[dict]:
    """专名检索（命中「标题含专名」的切片）。

    与 lexical_search 的区别：BM25 是「词重合度」，这条是
    「用户点名的东西在知识库里有没有对应的正式章节」——
    语义更窄，所以才可以让它承担「绕过余弦阈值」的准入判断。
    """
    from . import vector_index

    return vector_index.search_strong(query, n_results=n_results)


def vector_stats() -> dict:
    """知识库统计：只查 MySQL，不加载任何向量索引。"""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM rag_chunks")
            n = int(cur.fetchone()[0])
    return {"collection": KB_COLLECTION, "count": n, "backend": "mysql+memory"}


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
