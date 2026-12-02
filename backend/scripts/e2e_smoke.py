"""端到端联调脚本：start -> chat(stream) -> evaluate，验证全链路落库。

用法：
    python backend/scripts/e2e_smoke.py

注意：会真实调用 LLM（MiniMax），产生少量 token 开销。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from fastapi.testclient import TestClient

from backend import database as db
from backend.main import app

client = TestClient(app)


def step(name: str) -> None:
    print(f"\n=== {name} ===")


def main() -> None:
    step("0. 联调前数据库状态")
    before_sessions = len(db.list_sessions(limit=200))
    before_reports = len(db.get_reports())
    print(f"会话数: {before_sessions}, 报告数: {before_reports}")

    step("1. 加载场景")
    r = client.get("/api/training/scenarios")
    scenarios = r.json()["scenarios"]
    scenario = scenarios[0]
    print(f"场景: {scenario['id']} - {scenario['title']}")

    step("2. 开始演练 (training/start)")
    r = client.post(
        "/api/training/start",
        json={
            "student_name": "联调测试学员",
            "student_id": "E2E-2026",
            "scenario_id": scenario["id"],
        },
    )
    print(f"状态: {r.status_code}")
    if r.status_code != 200:
        print("失败:", r.json())
        return
    data = r.json()
    agent_session_id = data["session_id"]
    db_session_id = data.get("db_session_id")
    print(f"agent_session: {agent_session_id}")
    print(f"db_session: {db_session_id}")
    print(f"开场: {data['opening_message'][:80]}...")
    if data.get("db_warning"):
        print("落库警告:", data["db_warning"])

    step("3. 对话一轮 (chat/stream)")
    r = client.post(
        "/api/chat/stream",
        json={"session_id": agent_session_id, "message": "你好，我想看看今天有什么新款包包。"},
    )
    print(f"状态: {r.status_code}")
    if r.status_code != 200:
        print("失败:", r.text[:300])
        return
    tokens, events = [], []
    for block in r.text.split("\n\n"):
        event_name, data_line = None, None
        for line in block.splitlines():
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("data: "):
                data_line = line[6:]
        if event_name:
            events.append(event_name)
        if data_line:
            try:
                payload = json.loads(data_line)
                if "content" in payload:
                    tokens.append(payload["content"])
            except Exception:
                pass
    customer_reply = "".join(tokens)
    print(f"事件: {events[-5:]}")
    print(f"客户回复: {customer_reply[:120]}...")
    if not customer_reply:
        print("⚠️ 客户无回复，跳过评价落库验证")

    step("4. 结束演练 + 教练评价 (training/evaluate)")
    r = client.post(
        "/api/training/evaluate",
        json={
            "session_id": agent_session_id,
            "student_name": "联调测试学员",
            "student_id": "E2E-2026",
            "scenario_id": scenario["id"],
        },
    )
    print(f"状态: {r.status_code}")
    if r.status_code != 200:
        print("失败:", r.text[:300])
        return
    eval_data = r.json()
    print(f"报告 ID: {eval_data.get('db_report_id')}")
    print(f"报告前 100 字: {eval_data['evaluation'][:100]}...")
    if eval_data.get("db_warning"):
        print("落库警告:", eval_data["db_warning"])

    step("5. 验证落库结果")
    turns = db.get_turns(db_session_id) if db_session_id else []
    print(f"轮次数: {len(turns)}")
    for t in turns:
        print(f"  turn {t['turn_index']}: 销售={t['sales_message'][:30]!r} 客户={t['customer_message'][:30]!r}")
    reports = db.get_reports(session_id=db_session_id) if db_session_id else []
    print(f"报告数: {len(reports)}")
    for rep in reports:
        print(f"  report {rep['report_id']}: 总分={rep['total_score']}")

    after_sessions = len(db.list_sessions(limit=200))
    after_reports = len(db.get_reports())
    print(f"\n会话: {before_sessions} -> {after_sessions} (+{after_sessions - before_sessions})")
    print(f"报告: {before_reports} -> {after_reports} (+{after_reports - before_reports})")

    step("6. 通过 API 回读会话详情")
    r = client.get(f"/api/sessions/{db_session_id}/db")
    print(f"状态: {r.status_code}, turns={len(r.json().get('turns', []))}, reports={len(r.json().get('reports', []))}")


if __name__ == "__main__":
    main()
