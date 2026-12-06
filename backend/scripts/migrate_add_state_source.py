"""给 turns 增加 state_source 列（幂等）。

记录 state_after 的来源：model / derived / carried / NULL。

为什么需要这一列：
    优化前 state_after 缺失率 22%（174/223）。补齐状态有两条路——要么让
    模型更听话（不可靠），要么后端按证据推导。但推导出来的状态和模型自己
    说的状态如果混在同一列里，"模型遵从率"这个指标就废了：分不清哪些是
    模型判断、哪些是后端推断。
    早期版本用过"缺失就填 observing"的粗暴兜底，结果 57/119 轮看起来都是
    "观察中"，合规率只能靠人肉猜。这一列就是为了让两个指标重新可分：
        模型遵从率 = state_source='model' 占比
        状态覆盖率 = state_after IS NOT NULL 占比

老数据该列为 NULL —— 表示"当时没有记录来源"，不是"来源为空"。
历史行不回填：无法判断当时是模型说的还是兜底填的。

用法：
    python backend/scripts/migrate_add_state_source.py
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
                "WHERE table_schema = DATABASE() AND table_name = 'turns' "
                "AND column_name = 'state_source'"
            )
            if cur.fetchone()[0]:
                print("state_source 列已存在，跳过")
                return
            cur.execute(
                "ALTER TABLE turns ADD COLUMN state_source VARCHAR(16) NULL "
                "COMMENT 'state_after 来源：model/derived/carried' AFTER state_after"
            )
            print("[OK] 已添加 turns.state_source")


if __name__ == "__main__":
    main()
