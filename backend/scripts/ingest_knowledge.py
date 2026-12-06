"""从仓库里的 markdown 重建知识库切片（rag_chunks）。

为什么需要这个脚本：
    优化前 rag_chunks 只能从 data/chroma_db/chroma.sqlite3 迁移，
    而那个 sqlite **不在版本库里**（chromadb 的 Rust 绑定在本机 Python 3.12
    上打开即段错误，早已被弃用）。结果是：拿到一份代码 clone 下来，
    知识库是空的，检索测试全部 skip，CI 也就没法验证检索链路。

    知识源的 markdown（luxury_sales/*.md）本来就在仓库里，切片规则也
    能精确复刻，所以直接读源文件重建。

切片规则（与历史 Chroma 切片逐字一致，见 tests/test_ingest_knowledge.py）：
    - 按 H2（## 标题）切段，文件级引言（"> 教练用途：…"）不进切片
    - chunk_id    = <相对路径>#<段序号>（0 起）
    - source_path = <相对路径>#<段序号>（与 chunk_id 相同；document_id 才是文件级路径）
    - title       = H2 标题文本，如 "2.1 Speedy"
    - heading_path = "<H1 标题> > <H2 标题>"，如 "02 LV 产品基础 > 2.1 Speedy"
    - content     = "# <H1>\n## <H2>\n\n<段正文>"（段正文含结尾的 --- 分隔线）
    - category    = 所在目录名（luxury_sales -> 品牌知识；其他 -> general）

教练方法论文档（backend/data/general/*.md）是**另一套**规则，
与历史 Chroma 里那 3 条 general 切片逐字一致：
    - 整篇作为一条切片（这些文档没有 H2，也不该被拆）
    - chunk_id = source_path = document_id = <文件名>（不带目录、不带段序号）
    - title    = H1 标题文本（如 "Sales Rubric"）
    - heading_path = ""（这些文档没有章节层级）
    - content  = 整个文件去掉首尾空白
    - category = "general"

为什么这 3 篇也要进版本库：
    它们的原始出处是 project_class_all_ragplus 这个 submodule 里的
    workspace_coach/skills/coach_evaluation_skill/references/，
    而该 submodule **不在 .gitmodules 里**（只有一条 gitlink，没有映射），
    CI 上根本拉不下来。于是 ingest 只能重建 53 条品牌切片，
    线上那 3 条 general 切片在 CI 里凭空消失——
    分类白名单的"反证"用例（不过滤时确实能命中 general）因此直接失败，
    白名单的有效性在 CI 上等于没验证。
    把这 3 篇原样 vendored 进 backend/data/general/ 之后，
    任何机器上重建出来的都是同样的 56 条。

用法：
    python backend/scripts/ingest_knowledge.py --check      # 只比对，不写库
    python backend/scripts/ingest_knowledge.py              # 写入（幂等 upsert）
    python backend/scripts/ingest_knowledge.py --rebuild    # 连向量一起重算
"""
from __future__ import annotations

import argparse
import struct
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db  # noqa: E402
from backend.embedding import embed_text  # noqa: E402

# 要入库的知识目录（相对仓库根）。子目录名即 category。
SOURCE_DIRS = ("luxury_sales",)

# 教练方法论文档：整篇一条切片，chunk_id 就是文件名（不带目录）。
# 见文件头"另一套规则"那段说明。
GENERAL_DIR = "backend/data/general"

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


def split_sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    """按 H2 切段，返回 (H1 标题, [(H2 标题, 正文), ...])。"""
    lines = text.splitlines()
    h1 = ""
    for line in lines:
        if line.startswith("# "):
            h1 = line[2:].strip()
            break

    sections: list[tuple[str, str]] = []
    current_head = ""
    current_body: list[str] = []
    for line in lines:
        if line.startswith("## "):
            if current_head:
                sections.append((current_head, "\n".join(current_body).strip()))
            current_head = line[3:].strip()
            current_body = []
        elif current_head:
            current_body.append(line)
    if current_head:
        sections.append((current_head, "\n".join(current_body).strip()))
    return h1, sections


def build_chunks(root: Path) -> list[dict]:
    """扫描源目录，生成切片列表（不碰数据库）。"""
    chunks: list[dict] = []
    for dirname in SOURCE_DIRS:
        folder = root / dirname
        if not folder.is_dir():
            continue
        for md in sorted(folder.glob("*.md")):
            # README 是目录说明，不是知识内容，入库只会变成噪声切片。
            if md.name.lower() == "readme.md":
                continue
            rel = md.relative_to(root).as_posix()
            h1, sections = split_sections(md.read_text(encoding="utf-8"))
            for idx, (head, body) in enumerate(sections):
                if not body:
                    continue
                chunks.append({
                    "chunk_id": f"{rel}#{idx}",
                    "source_path": f"{rel}#{idx}",
                    "title": head,
                    "heading_path": f"{h1} > {head}" if h1 else head,
                    "category": dirname,
                    "document_id": rel,
                    "tags": "[]",
                    "scenario_ids": "[]",
                    "content": f"# {h1}\n## {head}\n\n{body}",
                })
    # 教练方法论文档：整篇一条，chunk_id 就是文件名。
    # 与历史 Chroma 里那 3 条 general 切片逐字一致（chunk_id 不带目录、
    # heading_path 为空、content 是整篇去掉首尾空白）。
    general_dir = root / GENERAL_DIR
    if general_dir.is_dir():
        for md in sorted(general_dir.glob("*.md")):
            raw = md.read_text(encoding="utf-8").strip()
            if not raw:
                continue
            title = ""
            for line in raw.splitlines():
                if line.startswith("# "):
                    title = line[2:].strip()
                    break
            chunks.append({
                "chunk_id": md.name,
                "source_path": md.name,
                "title": title,
                "heading_path": "",
                "category": "general",
                "document_id": md.name,
                "tags": "[]",
                "scenario_ids": "[]",
                "content": raw,
            })
    return chunks


def _existing() -> dict[str, dict]:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT chunk_id, source_path, title, heading_path, category, "
                "content FROM rag_chunks"
            )
            cols = [d[0] for d in cur.description]
            return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只比对现有切片，不写库")
    ap.add_argument("--rebuild", action="store_true", help="连同向量一起重算")
    args = ap.parse_args()

    chunks = build_chunks(PROJECT_ROOT)
    if not chunks:
        print("没有解析到任何切片：源目录为空？")
        return 1

    existing = _existing()
    chunk_ids = {c["chunk_id"] for c in chunks}
    missing = [c for c in chunks if c["chunk_id"] not in existing]
    differing = []
    for c in chunks:
        old = existing.get(c["chunk_id"])
        if not old:
            continue
        for field in ("source_path", "title", "heading_path", "category", "content"):
            if (old.get(field) or "") != (c.get(field) or ""):
                differing.append((c["chunk_id"], field))
                break
    extra = [cid for cid in existing if cid not in chunk_ids]

    print(f"源文件解析出 {len(chunks)} 条切片")
    print(f"  库里已有      : {len(existing)}")
    print(f"  缺失（需新增）: {len(missing)}")
    print(f"  字段不一致     : {len(differing)}")
    print(f"  库里有、源没有 : {len(extra)}")
    for cid, field in differing[:5]:
        print(f"    ! {cid} 字段 {field} 不一致")
    if missing:
        print("  缺失样例:", ", ".join(c["chunk_id"] for c in missing[:5]))
    if extra:
        print("  多余样例:", ", ".join(extra[:5]))

    if args.check:
        print("\n[check] 未写库")
        return 0

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(DDL)
            for c in chunks:
                vector = None
                if not args.rebuild:
                    cur.execute(
                        "SELECT vector FROM rag_chunks WHERE chunk_id=%s",
                        (c["chunk_id"],),
                    )
                    row = cur.fetchone()
                    if row:
                        vector = row[0]
                if vector is None:
                    vector = pack(embed_text(c["content"]))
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
                        c["content"], vector, "hash-ngram-1024",
                    ),
                )
            cur.execute("SELECT COUNT(*) FROM rag_chunks")
            print(f"\n[OK] rag_chunks 共 {cur.fetchone()[0]} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
