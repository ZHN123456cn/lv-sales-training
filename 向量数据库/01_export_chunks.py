"""把 MySQL 里的知识切片导出成 jsonl，供建索引用。

为什么要导出成文件而不是每次直连：索引重建要跑很多遍（换 embedding、
换索引参数），直连数据库会让"某一版索引是用哪版数据建的"说不清。
落成 jsonl 后，每次实验都能指认输入。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from backend.database import list_rag_chunks  # noqa: E402

OUT = Path(__file__).parent / "data" / "chunks.jsonl"


def main() -> None:
    rows = list_rag_chunks()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    with OUT.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps({
                "chunk_id": r["chunk_id"],
                "source": r.get("source_path") or "",
                "heading": r.get("heading_path") or r.get("title") or "",
                "category": r.get("category") or "",
                "content": r.get("content") or "",
            }, ensure_ascii=False) + "\n")
    print(f"导出 {len(rows)} 条 -> {OUT}")


if __name__ == "__main__":
    main()
