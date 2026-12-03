"""给 coach_reports 增加 citations 列（幂等）。

记录教练评估时注入的知识库切片，用于报告溯源。
老报告该列为 NULL —— 表示"当时还没做知识注入"，不是"注入了但为空"。

用法：
    python backend/scripts/migrate_add_citations.py
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db  # noqa: E402


def main() -> None:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = 'coach_reports' "
                "AND column_name = 'citations'"
            )
            if cur.fetchone()[0]:
                print("citations 列已存在，跳过")
                return
            cur.execute(
                "ALTER TABLE coach_reports ADD COLUMN citations JSON NULL "
                "COMMENT '评估时注入的知识库切片（JSON）' AFTER markdown_report"
            )
            print("[OK] 已添加 coach_reports.citations")


if __name__ == "__main__":
    main()
