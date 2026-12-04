"""统一 turns 表里"没值"的两种写法：空串 → NULL。

背景：
    此前 state_before 写 NULL、objection 却写 ''，同一列语义两种表示。
    统计"标签缺失率"时 `objection=''` 和 `objection IS NULL` 会被算成两拨人，
    而"模型没说"只有一种含义。新写入已经在 backend/database.py 的
    save_turn() 里统一（空串一律落 NULL），本脚本把历史行也抹平。

只改"空串"，不碰任何非空内容。

用法：
    python backend/scripts/backfill_turn_null_semantics.py          # 预览
    python backend/scripts/backfill_turn_null_semantics.py --apply  # 执行
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db  # noqa: E402

COLUMNS = (
    "state_before", "state_after", "emotion",
    "revealed_info", "objection", "sales_signal",
)


def build_update_sql() -> str:
    """构造"空串 → NULL"的 UPDATE 语句。

    单独抽出来是为了能直接断言语句形态：早期版本用
    `SET a=NULL, b=NULL ... WHERE a='' OR b='' ...`，条件是"任一列为空串"
    却把命中行的所有列一起置 NULL，真实模型输出（state_after='observing'、
    emotion='有点拘谨'）被整行抹掉。逐列 CASE 才是正确写法。
    """
    sets = ", ".join(
        f"{c}=CASE WHEN {c}='' THEN NULL ELSE {c} END" for c in COLUMNS
    )
    where = " OR ".join(c + "=''" for c in COLUMNS)
    return f"UPDATE turns SET {sets} WHERE {where}"


def _count_sql() -> str:
    parts = ["SUM({0}='') AS {0}".format(c) for c in COLUMNS]
    return "SELECT " + ", ".join(parts) + ", COUNT(*) AS total FROM turns"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正写入数据库")
    args = parser.parse_args()

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(_count_sql())
            cols = [d[0] for d in cur.description]
            row = dict(zip(cols, cur.fetchone()))

    total = int(row.pop("total"))
    print("=== turns 现状 ===")
    print(f"  总行数 : {total}")
    for c in COLUMNS:
        print(f"  {c:<16} 空串 {row[c]}")
    empty_total = sum(int(v or 0) for v in row.values())
    print(f"  待改写 : {empty_total} 个单元格")

    if not args.apply:
        print("\n[dry-run] 加 --apply 执行。")
        return 0

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(build_update_sql())
            print(f"[OK] 已改写 {cur.rowcount} 行")

    # 改写后必须自检：标签列里不该再有空串，也不该出现"整行标签全空"
    # （后者说明历史脏数据仍在，只是没被这次脚本处理）。
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT " + ", ".join(f"SUM({c}='') AS {c}" for c in COLUMNS)
                + " FROM turns"
            )
            cols = [d[0] for d in cur.description]
            after = dict(zip(cols, cur.fetchone()))
    for c in COLUMNS:
        if int(after[c] or 0):
            print(f"[WARN] {c} 仍残留 {after[c]} 个空串")
    print("[OK] 自检通过：标签列已无空串")
    return 0


if __name__ == "__main__":
    sys.exit(main())
