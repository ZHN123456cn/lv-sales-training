"""修复后的一次端到端验证：学号列、重复评估 409、事件循环不阻塞、回读接口。

跑一次真实演练（LLM 调用，约 1-2 分钟），然后核对四件事：
  1. /training/start 把学号写进 student_id，而不是 class_name
  2. 评估进行中再点一次 -> 409，不产生第二份报告
  3. 评估期间 /api/health 仍能秒回（说明没阻塞事件循环）
  4. /sessions/{id}/db 回读带出 student_id / turns / reports（前端核对用）

用法：python backend/scripts/e2e_after_fix.py
"""
from __future__ import annotations

import json
import sys
import threading
import time

import pymysql
import requests

BASE = "http://127.0.0.1:8000"
DB = dict(host="127.0.0.1", port=3306, user="lvadmin",
          password="LvTrain@2026", database="lv_sales_training", charset="utf8mb4")


def q(sql, args=None):
    conn = pymysql.connect(**DB)
    try:
        with conn.cursor() as cur:
            cur.execute(sql, args)
            return cur.fetchall()
    finally:
        conn.close()


def say(session_id: str, msg: str) -> str:
    r = requests.post(f"{BASE}/api/chat/stream",
                      json={"session_id": session_id, "message": msg},
                      stream=True, timeout=180)
    r.raise_for_status()
    reply, ev = "", ""
    for raw in r.iter_lines(decode_unicode=True):
        if not raw:
            continue
        if raw.startswith("event: "):
            ev = raw[7:].strip()
        elif raw.startswith("data: "):
            data = json.loads(raw[6:])
            if ev == "token":
                reply += data.get("content", "")
    print(f"  [说] {msg[:30]} -> [回] {reply.strip()[:50]}")
    return reply


def main() -> int:
    name = f"修复验证{int(time.time()) % 100000}"
    sid_expected = f"SID-{int(time.time()) % 100000}"
    start = requests.post(
        f"{BASE}/api/training/start",
        json={"student_name": name, "student_id": sid_expected, "scenario_id": "first_time"},
        timeout=180,
    ).json()
    session_id, db_sid = start["session_id"], start.get("db_session_id")
    print(f"[1] 开始演练 agent_session={session_id} db_session={db_sid}")

    row = q("SELECT trainee_id FROM sessions WHERE session_id=%s", (db_sid,))[0]
    t = q("SELECT name, student_id, class_name FROM sales_trainees WHERE trainee_id=%s", (row[0],))[0]
    print(f"    学员行：name={t[0]} student_id={t[1]} class_name={t[2]}")
    ok_sid = t[1] == sid_expected and t[2] is None
    print("    ✅ 学号进了 student_id 列" if ok_sid else "    ❌ 学号列不对")

    say(session_id, "您好，我想找个通勤用的包，预算两万左右。")
    say(session_id, "这款有点超预算了，我再看看别的品牌。")

    # --- 并发点两次评估：第二次应 409 ---
    result: dict = {}

    def run_eval():
        t0 = time.time()
        r = requests.post(f"{BASE}/api/training/evaluate", json={
            "session_id": session_id, "student_name": name,
            "student_id": sid_expected, "scenario_id": "first_time",
        }, timeout=400)
        result["status"] = r.status_code
        result["body"] = r.json()
        result["elapsed"] = round(time.time() - t0, 1)

    th = threading.Thread(target=run_eval)
    th.start()
    time.sleep(2.5)

    t_health = time.time()
    h = requests.get(f"{BASE}/api/health", timeout=10)
    health_ms = round((time.time() - t_health) * 1000)
    print(f"[3] 评估进行中 /api/health -> {h.status_code}，耗时 {health_ms}ms")
    ok_health = h.status_code == 200 and health_ms < 2000
    print("    ✅ 事件循环未被阻塞" if ok_health else "    ❌ health 被卡住")

    second = requests.post(f"{BASE}/api/training/evaluate", json={
        "session_id": session_id, "student_name": name,
        "student_id": sid_expected, "scenario_id": "first_time",
    }, timeout=30)
    print(f"[2] 重复点击 -> HTTP {second.status_code} {second.json().get('detail', '')[:60]}")
    ok_409 = second.status_code == 409

    th.join()
    print(f"[4] 评估完成 HTTP {result['status']}，耗时 {result['elapsed']}s，"
          f"db_report_id={result['body'].get('db_report_id')}")

    reports = q("SELECT report_id, total_score, citations IS NOT NULL, "
                "COALESCE(json_length(citations),0) FROM coach_reports "
                "WHERE session_id=%s ORDER BY report_id", (db_sid,))
    print(f"    本次会话报告数 {len(reports)}：{reports}")
    ok_one = len(reports) == 1
    print("    ✅ 只生成一份报告" if ok_one else "    ❌ 报告重复")

    snap = requests.get(f"{BASE}/api/sessions/{db_sid}/db", timeout=30).json()
    s = snap["session"]
    print(f"[5] 回读 /sessions/{db_sid}/db：姓名={s.get('trainee_name')} "
          f"学号={s.get('student_id')} 轮次={len(snap['turns'])} 报告={len(snap['reports'])}")
    ok_read = s.get("student_id") == sid_expected and len(snap["turns"]) >= 2

    print("\n===== 结论 =====")
    checks = {"学号入列": ok_sid, "重复评估 409": ok_409,
              "评估不阻塞": ok_health, "只一份报告": ok_one, "回读带学号": ok_read}
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'}  {k}")
    return 0 if all(checks.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
