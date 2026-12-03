"""收尾滞留的演练会话：active 太久没结束的，标为 aborted。

为什么需要：
    页面关掉、浏览器崩溃、用户点完评估就再没回来——sessions 就永远停在
    active。列表里越积越多，学员分不清"我到底练完没有"，统计也失真。

判定规则：status='active' 且 started_at 早于 N 小时前 → aborted。
默认只打印不修改，确认后再 --apply。

用法：
    python backend/scripts/reap_stale_sessions.py                 # 只看
    python backend/scripts/reap_stale_sessions.py --hours 6       # 换阈值
    python backend/scripts/reap_stale_sessions.py --apply         # 真改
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
    ap.add_argument("--hours", type=int, default=24, help="超过多少小时未收尾视为滞留（默认 24）")
    ap.add_argument("--apply", action="store_true", help="实际写入（默认 dry-run）")
    args = ap.parse_args()

    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT session_id, trainee_id, scenario_id, started_at
                FROM sessions
                WHERE status = 'active' AND started_at < NOW() - INTERVAL %s HOUR
                ORDER BY started_at
                """,
                (args.hours,),
            )
            rows = cur.fetchall()

    if not rows:
        print(f"没有超过 {args.hours} 小时仍 active 的会话")
        return 0

    print(f"滞留会话 {len(rows)} 场（阈值 {args.hours}h）：")
    for sid, tid, scenario, started in rows:
        print(f"  session={sid} trainee={tid} scenario={scenario} started={started}")

    if not args.apply:
        print("\n[dry-run] 加 --apply 执行收尾")
        return 0

    ids = [r[0] for r in rows]
    placeholders = ",".join(["%s"] * len(ids))
    with db.get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE sessions SET status='aborted', ended_at=NOW() "
                f"WHERE session_id IN ({placeholders}) AND status='active'",
                tuple(ids),
            )
            affected = cur.rowcount
    print(f"[OK] 已收尾 {affected} 场")
    return 0


if __name__ == "__main__":
    sys.exit(main())
