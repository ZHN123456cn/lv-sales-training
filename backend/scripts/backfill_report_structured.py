"""回填历史教练报告的结构化字段。

背景：coach_reports 的 dimension_scores / strengths / weaknesses /
evidence_quotes / rewrite_suggestions / growth_summary 六列长期为空，
报告内容只存在 markdown_report 里。本次把解析器接进写入端之后，
历史数据需要一次性补齐，否则"成长曲线"只能从新报告开始有数。

只填空值，不覆盖已有内容：已有值说明是写入端产出的，比回填解析更可信。
解析不出来的留 NULL，并在末尾汇总——不编造。

用法：
    python backend/scripts/backfill_report_structured.py            # 预览
    python backend/scripts/backfill_report_structured.py --apply    # 写入
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import database as db  # noqa: E402
from backend.report_parser import parse_report  # noqa: E402

COLUMNS = (
    "dimension_scores",
    "strengths",
    "weaknesses",
    "evidence_quotes",
    "rewrite_suggestions",
    "growth_summary",
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写入（默认只预览）")
    args = ap.parse_args()

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT report_id, markdown_report, {', '.join(COLUMNS)} "
                "FROM coach_reports ORDER BY report_id"
            )
            rows = cur.fetchall()
            names = [d[0] for d in cur.description]

    filled = skipped = empty = 0
    for row in rows:
        rec = dict(zip(names, row))
        rid = rec["report_id"]
        parsed = parse_report(rec.get("markdown_report") or "")

        updates: dict[str, str | None] = {}
        for col in COLUMNS:
            if rec.get(col):
                continue  # 已有值不覆盖
            value = parsed.get(col)
            if not value:
                continue
            updates[col] = value if isinstance(value, str) else json.dumps(
                value, ensure_ascii=False
            )

        if not updates:
            empty += 1
            continue

        missing = [c for c in COLUMNS if c not in updates and not rec.get(c)]
        tail = f"（仍缺 {','.join(missing)}）" if missing else ""
        print(f"报告 {rid}: 填 {len(updates)} 列 {list(updates)}{tail}")

        if args.apply:
            cols = ", ".join(f"{c} = %s" for c in updates)
            with db.get_conn() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE coach_reports SET {cols} WHERE report_id = %s",
                        (*updates.values(), rid),
                    )
            filled += 1
        else:
            skipped += 1

    if args.apply:
        print(f"\n已回填 {filled} 条，无可填 {empty} 条")
    else:
        print(f"\n预览：可回填 {skipped} 条，无可填 {empty} 条（加 --apply 写入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
