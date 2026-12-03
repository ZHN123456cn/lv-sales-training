"""一次性迁移脚本：SQLite 业务库 -> MySQL，RAG 向量 -> Chroma。

可重复执行（幂等）：MySQL 用 INSERT ... ON DUPLICATE KEY UPDATE，Chroma upsert。

注意：本脚本导入的是原始 qwen3 语义向量。当前知识库为离线哈希 embedding，
重建向量请运行 migrate_rag_chunks.py --rebuild。

用法：
    python backend/scripts/migrate_to_mysql_chroma.py

历史脚本（2026-12 之前）：其中的 Chroma 部分已不可用——chromadb 1.5.9
在本机 Python 3.12 上会段错误，且知识库已迁到 MySQL rag_chunks。
仅 MySQL 六张表的 DDL 与业务数据迁移逻辑仍有参考价值；
切片迁移请看 migrate_rag_chunks.py。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pymysql
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

SQLITE_BIZ = PROJECT_ROOT / "project_class_all_ragplus" / "data" / "sales_training.db"
SQLITE_RAG = PROJECT_ROOT / "project_class_all_ragplus" / ".rag" / "rag.sqlite3"

MYSQL_CONFIG = {
    "host": os.getenv("MYSQL_HOST", "localhost"),
    "port": int(os.getenv("MYSQL_PORT", "3306")),
    "user": os.getenv("MYSQL_USER", "lvadmin"),
    "password": os.getenv("MYSQL_PASSWORD", "LvTrain@2026"),
    "database": os.getenv("MYSQL_DATABASE", "lv_sales_training"),
    "charset": "utf8mb4",
}

CHROMA_PERSIST_DIR = PROJECT_ROOT / "data" / "chroma_db"
CHROMA_COLLECTION = "lv_sales_training_rag"

DDL = """
CREATE TABLE IF NOT EXISTS sales_trainees (
  trainee_id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(200) NOT NULL UNIQUE,
  class_name VARCHAR(200),
  created_at DATETIME
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS scenarios (
  scenario_id VARCHAR(100) PRIMARY KEY,
  name VARCHAR(300) NOT NULL,
  description TEXT,
  training_goal TEXT,
  key_skills TEXT,
  difficulty VARCHAR(50),
  is_active TINYINT NOT NULL DEFAULT 1,
  created_at DATETIME
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS customer_profiles (
  customer_profile_id VARCHAR(100) PRIMARY KEY,
  scenario_id VARCHAR(100) NOT NULL,
  name VARCHAR(200) NOT NULL,
  persona_type VARCHAR(100),
  background TEXT,
  surface_behavior TEXT,
  hidden_needs TEXT,
  budget_range VARCHAR(200),
  style_preference TEXT,
  main_concerns TEXT,
  objection_triggers TEXT,
  information_release_rules TEXT,
  state_transition_rules TEXT,
  success_conditions TEXT,
  difficulty VARCHAR(50),
  is_active TINYINT NOT NULL DEFAULT 1,
  created_at DATETIME,
  INDEX idx_profile_scenario (scenario_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS sessions (
  session_id INT AUTO_INCREMENT PRIMARY KEY,
  trainee_id INT NOT NULL,
  scenario_id VARCHAR(100) NOT NULL,
  customer_profile_id VARCHAR(100) NOT NULL,
  attempt_no INT NOT NULL,
  started_at DATETIME,
  ended_at DATETIME,
  status VARCHAR(50),
  agent_session_id VARCHAR(100) NULL,
  INDEX idx_agent_session (agent_session_id),
  INDEX idx_sessions_trainee (trainee_id),
  INDEX idx_sessions_scenario (scenario_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS turns (
  turn_id INT AUTO_INCREMENT PRIMARY KEY,
  session_id INT NOT NULL,
  turn_index INT NOT NULL,
  sales_message TEXT,
  customer_message TEXT,
  state_before TEXT,
  state_after TEXT,
  emotion TEXT,
  revealed_info TEXT,
  objection TEXT,
  sales_signal TEXT,
  created_at DATETIME,
  UNIQUE KEY uq_turn (session_id, turn_index),
  INDEX idx_turns_session (session_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS coach_reports (
  report_id INT AUTO_INCREMENT PRIMARY KEY,
  trainee_id INT NOT NULL,
  scenario_id VARCHAR(100) NOT NULL,
  session_id INT NOT NULL,
  report_type VARCHAR(100),
  total_score DOUBLE,
  dimension_scores TEXT,
  strengths TEXT,
  weaknesses TEXT,
  evidence_quotes TEXT,
  rewrite_suggestions TEXT,
  growth_summary TEXT,
  markdown_report TEXT,
  created_at DATETIME,
  INDEX idx_reports_session (session_id),
  INDEX idx_reports_trainee (trainee_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
"""

TABLES = ["sales_trainees", "scenarios", "customer_profiles", "sessions", "turns", "coach_reports"]


def ensure_database() -> None:
    """先不指定 database 连接，创建目标库（首次运行时库不存在）。"""
    bootstrap = {k: v for k, v in MYSQL_CONFIG.items() if k != "database"}
    conn = pymysql.connect(**bootstrap)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS {MYSQL_CONFIG['database']} "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        conn.commit()
        print(f"[OK] 数据库 {MYSQL_CONFIG['database']} 已就绪")
    finally:
        conn.close()


def migrate_business() -> None:
    conn = pymysql.connect(**MYSQL_CONFIG)
    try:
        with conn.cursor() as cur:
            for stmt in DDL.strip().split(";"):
                if stmt.strip():
                    cur.execute(stmt)
        conn.commit()
        print("[OK] MySQL 表结构已建立")

        src = sqlite3.connect(SQLITE_BIZ)
        src.row_factory = sqlite3.Row
        try:
            with conn.cursor() as cur:
                for table in TABLES:
                    rows = src.execute(f"SELECT * FROM {table}").fetchall()
                    if not rows:
                        print(f"  - {table}: 0 rows (skip)")
                        continue
                    data = [tuple(r) for r in rows]
                    cols = list(rows[0].keys())
                    placeholders = ", ".join(["%s"] * len(cols))
                    pk = {
                        "sales_trainees": "trainee_id",
                        "scenarios": "scenario_id",
                        "customer_profiles": "customer_profile_id",
                        "sessions": "session_id",
                        "turns": "turn_id",
                        "coach_reports": "report_id",
                    }[table]
                    updates = ", ".join(f"`{c}`=VALUES(`{c}`)" for c in cols if c != pk)
                    sql = f"INSERT INTO {table} ({', '.join(f'`{c}`' for c in cols)}) VALUES ({placeholders}) ON DUPLICATE KEY UPDATE {updates}"
                    cur.executemany(sql, data)
                    conn.commit()
                    print(f"  - {table}: {len(data)} rows migrated")
        finally:
            src.close()
    finally:
        conn.close()
    print("[OK] 业务数据迁移完成\n")


def migrate_rag() -> None:
    import chromadb

    CHROMA_PERSIST_DIR.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(CHROMA_PERSIST_DIR))
    collection = client.get_or_create_collection(
        name=CHROMA_COLLECTION,
        metadata={"hnsw:space": "cosine", "description": "LV销售培训知识库向量"},
    )

    src = sqlite3.connect(SQLITE_RAG)
    src.row_factory = sqlite3.Row
    try:
        rows = src.execute(
            """
            SELECT c.id, c.document_id, c.source_path, c.heading_path, c.content,
                   c.category, c.scenario_ids, c.tags, c.title,
                   e.embedding
            FROM rag_chunks c
            JOIN rag_embeddings e ON e.chunk_id = c.id
            ORDER BY c.id
            """
        ).fetchall()
    finally:
        src.close()

    ids, docs, embeddings, metadatas = [], [], [], []
    for r in rows:
        vec = json.loads(r["embedding"]) if isinstance(r["embedding"], str) else r["embedding"]
        ids.append(r["id"])
        docs.append(r["content"])
        embeddings.append(vec)
        metadatas.append({
            "document_id": r["document_id"],
            "source_path": r["source_path"],
            "heading_path": r["heading_path"],
            "category": r["category"],
            "scenario_ids": r["scenario_ids"],
            "tags": r["tags"],
            "title": r["title"],
        })

    if ids:
        collection.upsert(ids=ids, documents=docs, embeddings=embeddings, metadatas=metadatas)
    print(f"[OK] Chroma 向量迁移完成: {collection.count()} 条 (集合 {CHROMA_COLLECTION})")


def verify() -> None:
    conn = pymysql.connect(**MYSQL_CONFIG)
    try:
        with conn.cursor() as cur:
            print("\n=== MySQL 行数核对 ===")
            for table in TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {table}")
                print(f"  {table}: {cur.fetchone()[0]}")
    finally:
        conn.close()

    import chromadb
    client = chromadb.PersistentClient(path=str(CHROMA_PERSIST_DIR))
    col = client.get_collection(CHROMA_COLLECTION)
    print(f"  Chroma {CHROMA_COLLECTION}: {col.count()}")


if __name__ == "__main__":
    print("=== 开始迁移 SQLite -> MySQL + Chroma ===\n")
    ensure_database()
    migrate_business()
    migrate_rag()
    verify()
    print("\n=== 迁移完成 ===")
