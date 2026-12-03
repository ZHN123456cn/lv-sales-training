"""把内置场景同步进 MySQL scenarios 表，消除历史会话的场景外键孤儿。

背景：两套场景 ID 并存。训练链路走内置 `SCENARIOS`（first_time / gift_buyer /
lv_expert / high_net_worth / hesitant），而 MySQL scenarios 表里只有早期三条
（first_visit_needs / gift_recommendation / price_objection_value）。
于是 13 条历史会话的 scenario_id 在表里找不到，做统计/画像关联时全成孤儿。

处理方式不是改历史数据（那会把真实场景抹成别的名字），而是把内置场景补进
scenarios 表——表变成两套 ID 的并集，所有会话都能解析，/api/scenarios/db
也不会再和训练可选列表不一致。

幂等：按 scenario_id upsert，重复执行只更新文案。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import database as db  # noqa: E402
from backend.training_scenarios import SCENARIOS  # noqa: E402


def main() -> int:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            for sc in SCENARIOS:
                cur.execute(
                    """
                    INSERT INTO scenarios
                      (scenario_id, name, description, training_goal, key_skills,
                       difficulty, is_active, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, 1, NOW())
                    ON DUPLICATE KEY UPDATE
                      name = VALUES(name),
                      description = VALUES(description),
                      is_active = 1
                    """,
                    (
                        sc.id,
                        sc.title,
                        sc.description,
                        sc.opening_behavior,
                        None,
                        "中等",
                    ),
                )
            # 历史回填的会话当初没有场景信息，被写成 'unknown'。sessions.scenario_id
            # 是 NOT NULL，改 NULL 不行；但任其悬空又会让"按场景统计"多出一个
            # 无从解释的类别。折中：为它建一条 is_active=0 的哨兵场景，
            # 名字直接写明是历史未标注，既不冒充可选项，外键也能解析。
            cur.execute(
                """
                INSERT INTO scenarios
                  (scenario_id, name, description, training_goal, key_skills,
                   difficulty, is_active, created_at)
                VALUES ('unknown', '未标注场景（历史导入）',
                        '早期回填的会话未记录场景信息，仅用于占位，不可选。',
                        NULL, NULL, NULL, 0, NOW())
                ON DUPLICATE KEY UPDATE name = VALUES(name), is_active = 0
                """
            )
            print("已确保 'unknown' 哨兵场景存在（is_active=0，不可选）")

            cur.execute("SELECT scenario_id FROM scenarios ORDER BY scenario_id")
            ids = [r[0] for r in cur.fetchall()]
            print(f"scenarios 表现有 {len(ids)} 条：{ids}")

            cur.execute(
                "SELECT scenario_id, COUNT(*) FROM sessions "
                "WHERE scenario_id NOT IN (SELECT scenario_id FROM scenarios) "
                "GROUP BY scenario_id"
            )
            orphans = cur.fetchall()
            if orphans:
                print("仍有孤儿会话：", orphans)
                return 1
            print("会话场景外键全部可解析，孤儿 0 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
