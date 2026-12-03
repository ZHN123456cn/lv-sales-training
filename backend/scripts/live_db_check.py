"""实时落库验证：开一场演练，每说一句就查一次库，确认 turn 是否在对话过程中即时入库。

用法：python backend/scripts/live_db_check.py
"""
from __future__ import annotations

import json
import sys
import time

import pymysql
import requests

BASE = "http://127.0.0.1:8000"
DB = dict(host="127.0.0.1", port=3306, user="lvadmin",
          password="LvTrain@2026", database="lv_sales_training", charset="utf8mb4")


def db_query(sql, args=None):
    conn = pymysql.connect(**DB)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()
    finally:
        conn.close()


def snapshot(tag):
    turns = db_query("SELECT COUNT(*) FROM turns")[0][0]
    sessions = db_query("SELECT COUNT(*) FROM sessions")[0][0]
    reports = db_query("SELECT COUNT(*) FROM coach_reports")[0][0]
    print(f"[{tag}] sessions={sessions} turns={turns} reports={reports}")
    return turns


def session_turns(db_sid):
    rows = db_query(
        "SELECT turn_index, LEFT(sales_message,18), LEFT(customer_message,18), state_after, emotion "
        "FROM turns WHERE session_id=%s ORDER BY turn_index",
        (db_sid,),
    )
    print(f"  -> DB 里 session {db_sid} 已有 {len(rows)} 条 turn：")
    for r in rows:
        print("     ", r)
    return len(rows)


def say(session_id, msg):
    print(f"\n[说] {msg}")
    r = requests.post(f"{BASE}/api/chat/stream",
                      json={"session_id": session_id, "message": msg},
                      stream=True, timeout=180)
    r.raise_for_status()
    reply, done = "", {}
    for raw in r.iter_lines(decode_unicode=True):
        if not raw:
            continue
        if raw.startswith("event: "):
            ev = raw[7:].strip()
        elif raw.startswith("data: "):
            data = json.loads(raw[6:])
            if ev == "token":
                reply += data.get("content", "")
            elif ev == "done":
                done = data
            elif ev == "error":
                print("  !! error:", data)
    print(f"[回] {reply.strip()[:120]}")
    print(f"[done] {done}")
    return done


def main():
    snapshot("开始前")
    name = f"实时落库测试{int(time.time()) % 100000}"
    r = requests.post(f"{BASE}/api/training/start",
                      json={"student_name": name, "student_id": "test01",
                            "scenario_id": "first_time"}, timeout=180)
    r.raise_for_status()
    start = r.json()
    sid, db_sid = start["session_id"], start.get("db_session_id")
    print(f"\n[开场] agent_session={sid} db_session={db_sid}")
    print("  开场白：", (start.get("opening") or start.get("message") or "")[:100])
    print("  start 之后立刻查库：")
    session_turns(db_sid)

    say(sid, "您好，欢迎光临LV，请问今天想看点什么？")
    print("  第 1 轮说完，还没做评估，立刻查库：")
    n1 = session_turns(db_sid)
    snapshot("第1轮后")

    say(sid, "这款是今年新款的Capucines，手工缝制，您喜欢什么颜色？")
    print("  第 2 轮说完，仍然没做评估，立刻查库：")
    n2 = session_turns(db_sid)
    snapshot("第2轮后")

    print("\n===== 结论 =====")
    print(f"未做评估前 turns 已从 {n1 if n1 else 0} 涨到 {n2}：",
          "实时写入已生效" if n2 > 0 else "未实时写入")


if __name__ == "__main__":
    sys.exit(main())
