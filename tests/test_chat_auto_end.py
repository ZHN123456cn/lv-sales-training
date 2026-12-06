# -*- coding: utf-8 -*-
"""自动结束会话：判定在模型侧，收口必须在后端。

缺陷背景（2026-12-04 端到端验收 + 用户追问）：
    "自动结束会话"这条链路以前只靠前端那个 setTimeout(1200) 调
    /api/training/evaluate —— 而写 sessions.status='completed' 的只有
    evaluate 一处。于是：页面一关 / 用户一走 / evaluate 一失败，
    sessions 就永远停在 active。实测库里 active 积了 9 场，最老 25 小时。

    而且顾客不一定成交。不成交的会话（人设本来就是来比价的）没有任何
    收口路径，只能等 6 小时后的过期回收。

这里锁定三件事：
    1. 顾客成交 → 后端自己写 sessions（不依赖前端在场）；
    2. 没成交但轮数用满 → 同样收口，并带上 end_reason=max_turns；
    3. 没成交也没超轮 → 不收口（不能误伤正在进行的演练）。
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.dependencies import get_agent_manager, get_session_manager
from backend.routers import chat as chat_module
from backend.routers.chat import router


class _FakeLoop:
    def __init__(self, tokens):
        self._tokens = tokens

    def stream_run(self, _message, on_tool_call=None, on_tool_result=None):
        for t in self._tokens:
            yield t


class _FakeManager:
    def __init__(self, loop):
        self._loop = loop
        self.config = SimpleNamespace(
            session=SimpleNamespace(auto_save=False),
            resolved_work_dir=lambda: ".",
            scenario_prompts={},
        )

    def switch_agent(self, _agent_id):
        return None

    def register_scenario_prompt(self, _sid, _prompt):
        return None

    def get_or_create_loop(self, _session):
        return self._loop

    def try_acquire_session(self, _sid):
        return True

    def release_session(self, _sid):
        return None


class _FakeSessionManager:
    def __init__(self, session):
        self._session = session

    def load_session(self, _sid):
        return self._session

    def new_session(self, **_kwargs):
        return self._session

    def save_session(self, _session):
        return None


class _FakeCursor:
    def __init__(self):
        self._sql = ""

    def execute(self, sql, *_args, **_kwargs):
        self._sql = sql

    def fetchone(self):
        # 只有"按 agent_session_id 查 sessions"这一条该返回 session_id。
        # 查上一轮 state_after 的那条必须返回 None——否则 prev_state 会被
        # 塞成字符串 "7"，状态推导测试就全被污染了。
        if "state_after" in self._sql:
            return None
        return (7,)   # sessions.session_id

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass


class _FakeConn:
    def cursor(self):
        return _FakeCursor()

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        pass


class _FakeDB:
    """记录 end_session / save_turn 的调用，用来断言后端真的做了什么。"""

    def __init__(self):
        self.ended: list[tuple[int, str]] = []
        self.turns: list[dict] = []

    def get_conn(self):
        return _FakeConn()

    def save_turn(self, session_id, turn_index, sales_message, customer_message, **kwargs):
        self.turns.append({
            "session_id": session_id,
            "turn_index": turn_index,
            "sales_message": sales_message,
            "customer_message": customer_message,
            **kwargs,
        })
        return None

    def end_session(self, session_id, status="completed"):
        self.ended.append((int(session_id), status))


def _session(turns: int = 1):
    msgs = []
    for i in range(turns):
        msgs.append({"role": "user", "content": f"第{i + 1}轮学员发言"})
        msgs.append({"role": "assistant", "content": f"第{i + 1}轮顾客回复"})
    return SimpleNamespace(
        id="sess-auto-end",
        work_dir="agent:customer",
        scenario_id="hesitant",
        messages=msgs,
        touch=lambda: None,
    )


def _run(monkeypatch, tokens, turns=1, max_turns=20):
    """跑一轮 SSE 流，返回 (done 事件数据, 假 DB)。"""
    fake_db = _FakeDB()
    monkeypatch.setattr(chat_module, "db", fake_db)
    monkeypatch.setattr(chat_module, "AUTO_END_MAX_TURNS", max_turns)

    app = FastAPI()
    app.include_router(router)
    manager = _FakeManager(_FakeLoop(tokens))
    app.dependency_overrides[get_agent_manager] = lambda: manager
    app.dependency_overrides[get_session_manager] = lambda: _FakeSessionManager(_session(turns))
    client = TestClient(app)

    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"message": "我决定买这款了", "session_id": "sess-auto-end"},
    ) as resp:
        assert resp.status_code == 200
        lines = [
            (raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            for raw in resp.iter_lines()
            if raw
        ]

    done = {}
    for i, line in enumerate(lines):
        if line == "event: done" and i + 1 < len(lines):
            done = json.loads(lines[i + 1].split("data: ", 1)[1])
    return done, fake_db


PURCHASE_REPLY = [
    "（终于释然地笑了笑）好，那就 Speedy 25 吧，",
    "麻烦帮我包起来。\n[state:trust] [action:purchase] [emotion:满意] "
    "[info:通勤用] [objection:none] [signal:明确要求打包]",
]


def test_purchase_ends_session_in_backend(monkeypatch):
    """顾客成交：后端必须自己把 sessions 写 completed。"""
    done, fake_db = _run(monkeypatch, PURCHASE_REPLY)

    assert done.get("auto_end") is True, done
    assert done.get("purchase_detected") is True, done
    assert done.get("end_reason") == "purchase", done
    assert fake_db.ended == [(7, "completed")], (
        f"后端没有收口会话：{fake_db.ended}"
    )


def test_purchase_by_keyword_signal_also_ends_session(monkeypatch):
    """模型没写 [action:purchase]，但说了"帮我包起来"——同样要收口。"""
    done, fake_db = _run(
        monkeypatch,
        ["（点了点头）行吧，就这款吧，麻烦帮我包起来。"],
    )
    assert done.get("auto_end") is True, done
    assert done.get("end_reason") == "signal", done
    assert fake_db.ended == [(7, "completed")], fake_db.ended


def test_max_turns_ends_session(monkeypatch):
    """顾客一直不成交：轮数用满也要收口，否则会话永远占着 active。"""
    done, fake_db = _run(
        monkeypatch,
        ["（还是再想想吧）"],
        turns=2,
        max_turns=2,
    )
    assert done.get("auto_end") is True, done
    assert done.get("end_reason") == "max_turns", done
    assert done.get("purchase_detected") is None, done
    assert fake_db.ended == [(7, "completed")], fake_db.ended


def test_normal_turn_does_not_end_session(monkeypatch):
    """正常的一轮：不收口，不能误伤正在进行的演练。"""
    done, fake_db = _run(
        monkeypatch,
        ["（低头比较了两款）Speedy 25 和 Neverfull 我该选哪个？\n"
         "[state:hesitant] [action:continue] [emotion:好奇] [info:none] "
         "[objection:价格偏高] [signal:比较两款]"],
        turns=1,
        max_turns=20,
    )
    assert "auto_end" not in done, done
    assert fake_db.ended == [], fake_db.ended
