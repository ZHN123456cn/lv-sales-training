"""给 sales_trainees 里 class_name 为空的学员补班级（需显式指定班级名）。

背景：
    班级字段曾经是选填，库里 37/45 个学员的 class_name 是 NULL。
    表单已在 2026-12-05 改为必填，不会再产生新的 NULL；存量只能由管理员
    按真实名册补——**脚本拒绝凭空编班级**，必须传 --class。

用法：
    # 先看要补哪些（不写库）
    python backend/scripts/backfill_class_name.py --dry-run

    # 把所有未分班学员归到某个班
    python backend/scripts/backfill_class_name.py --class "2026 销售 3 班"

    # 只补指定学号
    python backend/scripts/backfill_class_name.py --class "2026 销售 3 班" --student-id S55
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--class", dest="class_name", default="", help="要写入的班级名")
    ap.add_argument("--student-id", default="", help="只补这一个学号")
    ap.add_argument("--dry-run", action="store_true", help="只列出待补学员，不写库")
    args = ap.parse_args()

    where = "(class_name IS NULL OR class_name = '')"
    params: list = []
    if args.student_id:
        where += " AND student_id = %s"
        params.append(args.student_id)

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT trainee_id, name, student_id FROM sales_trainees "
                f"WHERE {where} ORDER BY trainee_id",
                tuple(params),
            )
            rows = cur.fetchall()
            if not rows:
                print("没有未分班的学员，无需处理")
                return 0
            print(f"待补班级 {len(rows)} 人：")
            for tid, name, sid in rows:
                print(f"  #{tid:<4} {name}（{sid or '无学号'}）")

            if args.dry_run:
                print("\n[dry-run] 未写库")
                return 0

            if not args.class_name.strip():
                print(
                    "\n[拒绝] 未指定 --class。班级是真实名册数据，"
                    "脚本不会替你编一个默认值。",
                    file=sys.stderr,
                )
                return 2

            cur.execute(
                f"UPDATE sales_trainees SET class_name = %s WHERE {where}",
                (args.class_name.strip(), *params),
            )
            print(f"\n[OK] 已把 {cur.rowcount} 人归入「{args.class_name.strip()}」")
    return 0


if __name__ == "__main__":
    sys.exit(main())
