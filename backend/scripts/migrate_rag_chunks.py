"""把知识切片从 Chroma 的 sqlite 迁到 MySQL，并预计算向量。

为什么要搬：
    chromadb 1.5.9（Rust 绑定）在本机 Python 3.12.4 上打开客户端即崩溃——
    新建空库、add、query 全部 9/9 段错误，进程无声消失（uvicorn 侧表现为
    "Segmentation fault"）。健康检查虽然已经改成只读元数据，但评估时的
    `col.query()` 仍在热路径上，会直接把后端打死。
    56 条切片的规模下，精确余弦检索（numpy 矩阵乘）比 ANN 更准也更快，
    所以把检索改为「MySQL 存切片与向量 + 内存精确检索」，
    Chroma 仅保留为历史产物，不再参与运行时。

表结构：
    rag_chunks.chunk_id 主键（沿用 Chroma 的 embedding_id，便于对照）
    vector 存 float32 小端字节串；重建索引时整列重算

用法：
    python backend/scripts/migrate_rag_chunks.py            # 建表 + 从 Chroma 搬
    python backend/scripts/migrate_rag_chunks.py --rebuild  # 只重算向量（换 embedding 后）
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import struct
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from backend import database as db  # noqa: E402
from backend.embedding import VECTOR_DIM, embed_text  # noqa: E402

CHROMA_SQLITE = ROOT / "data" / "chroma_db" / "chroma.sqlite3"

DDL = """
CREATE TABLE IF NOT EXISTS rag_chunks (
  chunk_id VARCHAR(64) NOT NULL,
  source_path VARCHAR(255) NULL,
  title VARCHAR(255) NULL,
  heading_path VARCHAR(512) NULL,
  category VARCHAR(64) NULL,
  document_id VARCHAR(255) NULL,
  tags JSON NULL,
  scenario_ids JSON NULL,
  content MEDIUMTEXT NOT NULL,
  vector MEDIUMBLOB NOT NULL,
  embedding_model VARCHAR(64) NOT NULL DEFAULT 'hash-ngram-1024',
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (chunk_id),
  KEY idx_rag_source (source_path)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def pack(vec: list[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def load_from_chroma() -> list[dict]:
    """从 Chroma 的 sqlite 只读取文档与元数据（不启动 Chroma 客户端）。"""
    if not CHROMA_SQLITE.exists():
        raise SystemExit(f"找不到 Chroma 库：{CHROMA_SQLITE}")
    conn = sqlite3.connect(f"file:{CHROMA_SQLITE}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT id, embedding_id FROM embeddings ORDER BY id"
        ).fetchall()
        meta: dict[int, dict[str, str]] = {}
        for rid, key, val in conn.execute(
            "SELECT id, key, string_value FROM embedding_metadata"
        ):
            meta.setdefault(rid, {})[key] = val
    finally:
        conn.close()

    out = []
    for rid, embedding_id in rows:
        m = meta.get(rid, {})
        content = m.get("chroma:document") or ""
        if not content.strip():
            continue
        out.append({
            "chunk_id": str(embedding_id),
            "source_path": m.get("source_path"),
            "title": m.get("title"),
            "heading_path": m.get("heading_path"),
            "category": m.get("category"),
            "document_id": m.get("document_id"),
            "tags": m.get("tags"),
            "scenario_ids": m.get("scenario_ids"),
            "content": content,
        })
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rebuild", action="store_true", help="只重算已有行的向量")
    args = ap.parse_args()

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(DDL)
            print("rag_chunks 表已就绪")

            if args.rebuild:
                cur.execute("SELECT chunk_id, content FROM rag_chunks")
                rows = cur.fetchall()
                for chunk_id, content in rows:
                    cur.execute(
                        "UPDATE rag_chunks SET vector=%s, embedding_model=%s WHERE chunk_id=%s",
                        (pack(embed_text(content)), "hash-ngram-1024", chunk_id),
                    )
                print(f"已重算 {len(rows)} 条向量")
            else:
                chunks = load_from_chroma()
                for c in chunks:
                    cur.execute(
                        """
                        INSERT INTO rag_chunks
                          (chunk_id, source_path, title, heading_path, category,
                           document_id, tags, scenario_ids, content, vector, embedding_model)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON DUPLICATE KEY UPDATE
                          source_path=VALUES(source_path), title=VALUES(title),
                          heading_path=VALUES(heading_path), category=VALUES(category),
                          document_id=VALUES(document_id), tags=VALUES(tags),
                          scenario_ids=VALUES(scenario_ids), content=VALUES(content),
                          vector=VALUES(vector), embedding_model=VALUES(embedding_model)
                        """,
                        (
                            c["chunk_id"], c["source_path"], c["title"], c["heading_path"],
                            c["category"], c["document_id"], c["tags"], c["scenario_ids"],
                            c["content"], pack(embed_text(c["content"])), "hash-ngram-1024",
                        ),
                    )
                print(f"已从 Chroma 迁入 {len(chunks)} 条切片")

            cur.execute("SELECT COUNT(*), MIN(CHAR_LENGTH(content)), "
                        "ROUND(AVG(CHAR_LENGTH(content))), MAX(CHAR_LENGTH(content)) "
                        "FROM rag_chunks")
            cnt, mn, avg, mx = cur.fetchone()
            print(f"rag_chunks 共 {cnt} 条，字数 最短{mn} / 平均{avg} / 最长{mx}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
