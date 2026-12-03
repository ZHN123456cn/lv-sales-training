"""重建 Chroma 知识库为离线哈希 embedding（1024 维）。

原因：原 qwen3 语义向量需 Ollama 生成，本机无 Ollama；
为保证检索 API 离线可用，整库统一切换为哈希 embedding。

可重复执行（先删集合再建）。

用法：
    python backend/scripts/rebuild_chroma.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend.embedding import embed_batch, embed_text
from backend.database import CHROMA_COLLECTION, CHROMA_PERSIST_DIR, _get_chroma

SQLITE_RAG = PROJECT_ROOT / "project_class_all_ragplus" / ".rag" / "rag.sqlite3"


def main() -> None:
    raise SystemExit(
        "此脚本已停用：chromadb 1.5.9 在本机 Python 3.12 上会段错误（新建空库即崩），\n"
        "知识库已迁到 MySQL rag_chunks，检索改为内存精确余弦。\n"
        "重建向量请用：python backend/scripts/migrate_rag_chunks.py --rebuild\n"
        "首次从 Chroma 迁移请用：python backend/scripts/migrate_rag_chunks.py"
    )


def _legacy_main() -> None:
    """旧实现留档：Chroma 可用时可按原逻辑重建集合。"""
    src = sqlite3.connect(SQLITE_RAG)
    src.row_factory = sqlite3.Row
    try:
        rows = src.execute(
            """
            SELECT c.id, c.document_id, c.source_path, c.heading_path, c.content,
                   c.category, c.scenario_ids, c.tags, c.title
            FROM rag_chunks c
            ORDER BY c.id
            """
        ).fetchall()
    finally:
        src.close()

    print(f"源文档切片: {len(rows)} 条")
    docs = [r["content"] for r in rows]
    print("生成哈希向量（1024 维）...")
    vectors = embed_batch(docs)

    client = _get_chroma()
    try:
        client.delete_collection(CHROMA_COLLECTION)
        print(f"已删除旧集合: {CHROMA_COLLECTION}")
    except Exception:
        print("旧集合不存在，直接创建")
    col = client.create_collection(
        name=CHROMA_COLLECTION,
        metadata={
            "hnsw:space": "cosine",
            "description": "LV销售培训知识库（离线哈希embedding）",
            "embedding": "hash-ngram-1024",
        },
    )

    ids = [r["id"] for r in rows]
    metadatas = [
        {
            "document_id": r["document_id"],
            "source_path": r["source_path"],
            "heading_path": r["heading_path"],
            "category": r["category"],
            "scenario_ids": r["scenario_ids"],
            "tags": r["tags"],
            "title": r["title"],
        }
        for r in rows
    ]
    col.add(ids=ids, documents=docs, embeddings=vectors, metadatas=metadatas)
    print(f"[OK] 重建完成: {col.count()} 条，集合 {CHROMA_COLLECTION}")

    # 冒烟检索
    q_vec = embed_text("LV 品牌经典老花款式")
    hits = col.query(query_embeddings=[q_vec], n_results=3)
    print("\n=== 检索冒烟 ===")
    for cid, dist, doc in zip(hits["ids"][0], hits["distances"][0], hits["documents"][0]):
        print(f"  {cid[:55]} | distance={dist:.4f} | {doc[:40].replace(chr(10),' ')}")


if __name__ == "__main__":
    main()
