"""修正 sessions.customer_profile_id 的伪造外键。

背景（2026-12-04 端到端验收发现）：
    sessions.customer_profile_id 名义上指向 customer_profiles.customer_profile_id，
    但历史上有 30/36 条指向根本不存在的值——路由在取不到画像时回退成了
    scenario.id（把场景 ID 冒充成人设 ID），另外 3 条是 scenario_id='unknown'
    的迁移数据。

    这不是数据库约束报错（表上没有外键约束），所以它一直是静默的：
    库里存着"看起来像画像 ID"的场景 ID，谁也查不出它是假的。

修法：
    * 会话的场景能对上画像 → 指向该场景的真实画像；
    * 场景标识未知的迁移会话 → 指向 legacy_unknown 哨兵画像（inactive，
      永远不会被注入 prompt，只是让外键成立）。

用法：
    python backend/scripts/backfill_customer_profile_links.py          # 预览
    python backend/scripts/backfill_customer_profile_links.py --apply  # 执行
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from backend import database as db  # noqa: E402

LEGACY_UNKNOWN = "legacy_unknown"


def collect() -> tuple[list[dict], dict]:
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT customer_profile_id FROM customer_profiles")
            profile_ids = {str(r[0]) for r in cur.fetchall()}
            cur.execute(
                "SELECT s.session_id, s.scenario_id, "
                "       s.customer_profile_id AS current_profile, "
                "       p.customer_profile_id AS matched_profile, "
                "       (SELECT sp.customer_profile_id FROM customer_profiles sp "
                "         WHERE sp.scenario_id = s.scenario_id "
                "         ORDER BY sp.is_active DESC, sp.customer_profile_id LIMIT 1) "
                "         AS scenario_profile "
                "FROM sessions s "
                "LEFT JOIN customer_profiles p "
                "  ON p.customer_profile_id = s.customer_profile_id "
                "ORDER BY s.session_id"
            )
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]

    fixes: list[dict] = []
    stats = {"total": len(rows), "valid": 0, "fixable": 0, "unknown": 0}
    for row in rows:
        current = str(row["current_profile"])
        # 目标：会话场景绑定的生效画像；场景标识未知的迁移会话才用哨兵。
        target = row["scenario_profile"]
        reason = "场景已有画像"
        if not target:
            target = LEGACY_UNKNOWN if LEGACY_UNKNOWN in profile_ids else None
            reason = "场景标识未知，指向哨兵画像"
        if current == str(target or ""):
            stats["valid"] += 1
            continue
        if row["scenario_profile"]:
            stats["fixable"] += 1
        else:
            stats["unknown"] += 1
        fixes.append({**row, "target": str(target) if target else None, "reason": reason})
    return fixes, stats


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="真正写入数据库")
    args = parser.parse_args()

    fixes, stats = collect()
    print("=== 扫描结果 ===")
    print(f"  会话总数       : {stats['total']}")
    print(f"  外键已成立     : {stats['valid']}")
    print(f"  可按场景修正   : {stats['fixable']}")
    print(f"  场景未知(哨兵) : {stats['unknown']}")
    print()
    for item in fixes:
        print(f"  session={item['session_id']} "
              f"scenario={item['scenario_id']} "
              f"{item['current_profile']} -> {item['target']}  "
              f"（{item['reason']}）")

    if not args.apply:
        print("\n[dry-run] 加 --apply 执行。")
        return 0

    applied = 0
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            for item in fixes:
                if not item["target"]:
                    continue
                cur.execute(
                    "UPDATE sessions SET customer_profile_id = %s WHERE session_id = %s",
                    (item["target"], int(item["session_id"])),
                )
                applied += cur.rowcount
    print(f"[OK] 已修正 {applied} 条会话的画像外键")
    return 0


if __name__ == "__main__":
    sys.exit(main())
