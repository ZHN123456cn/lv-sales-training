"""给 sales_trainees 补 student_id 列，并把历史上写错的 class_name 拆分回来。

背景：表里没有 student_id 列，前端交上来的学号被塞进了 class_name。
后果是"按学号查学员/去重"做不到，而且班级字段里躺的是学号，语义错位。

历史数据不能一刀切清空：`23营销1班` 这种是真的班级，
`STU-20261203` 这种才是学号。按"含 班/级/系/院"判定为班级，其余视为学号搬走。

幂等：列已存在则跳过 ADD；搬过的行 class_name 会被置空，重复执行不会二次搬。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import database as db  # noqa: E402

CLASS_HINTS = ("班", "级", "系", "院", "class")


def column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT COUNT(*) FROM information_schema.columns
        WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s
        """,
        (table, column),
    )
    return cur.fetchone()[0] > 0


def main() -> int:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            if not column_exists(cur, "sales_trainees", "student_id"):
                cur.execute(
                    "ALTER TABLE sales_trainees "
                    "ADD COLUMN student_id VARCHAR(64) NULL COMMENT '学号' AFTER name"
                )
                print("[1/3] 已新增 student_id 列")
            else:
                print("[1/3] student_id 列已存在，跳过")

            cur.execute(
                "SELECT trainee_id, class_name FROM sales_trainees "
                "WHERE class_name IS NOT NULL AND class_name <> '' "
                "AND (student_id IS NULL OR student_id = '')"
            )
            rows = cur.fetchall()
            moved = kept = 0
            for trainee_id, class_name in rows:
                value = (class_name or "").strip()
                if not value:
                    continue
                if any(h in value for h in CLASS_HINTS):
                    kept += 1
                    continue
                cur.execute(
                    "UPDATE sales_trainees SET student_id = %s, class_name = NULL "
                    "WHERE trainee_id = %s",
                    (value, trainee_id),
                )
                moved += 1
            print(f"[2/3] 搬移学号 {moved} 条，保留班级 {kept} 条")

            cur.execute(
                """
                SELECT COUNT(*) FROM information_schema.statistics
                WHERE table_schema = DATABASE() AND table_name = 'sales_trainees'
                  AND index_name = 'idx_trainee_student_id'
                """
            )
            if cur.fetchone()[0] == 0:
                cur.execute(
                    "CREATE INDEX idx_trainee_student_id ON sales_trainees (student_id)"
                )
                print("[3/3] 已建 student_id 索引")
            else:
                print("[3/3] 索引已存在，跳过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
