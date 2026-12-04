"""SSE 保活：模型还在生成时，前端必须能收到"链路还活着"的信号。

缺陷背景（2026-12-04 端到端验收）：
    后端的"流式"是**假流式**——LLMClient 会先把整个响应读完再逐 chunk 回放，
    所以从"点下发送"到"第一个 token"之间链路上一个字节都没有。实测单轮
    对话要 82s 甚至 153s，而前端空闲看门狗是 130s：一次正常的慢回答会被
    判成"服务端无响应"。

    修法是在 SSE 里定期发一条注释行（以 ':' 开头）保活。这里验证：
    1. 慢响应期间确实会发出 `: keepalive`；
    2. 总时长超过上限时，错误事件会被正确抛出。
"""

from __future__ import annotations

import time
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.dependencies import get_agent_manager, get_session_manager
from backend.routers import chat as chat_module
from backend.routers.chat import router


class _SlowLoop:
    """模拟"模型想了很久才吐第一个 token"。"""

    def __init__(self, delay: float, tokens: list[str]):
        self.delay = delay
        self.tokens = tokens

    def stream_run(self, _message, on_tool_call=None, on_tool_result=None):
        time.sleep(self.delay)
        for t in self.tokens:
            yield t


class _FakeManager:
    def __init__(self, loop):
        self._loop = loop
        self.config = SimpleNamespace(
            session=SimpleNamespace(auto_save=False),
            resolved_work_dir=lambda: ".",
            scenario_prompts={},
        )
        self.scenario_prompts: dict[str, str] = {}

    def switch_agent(self, _agent_id):
        return None

    def register_scenario_prompt(self, sid, prompt):
        self.scenario_prompts[sid] = prompt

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

    def new_session(self, **kwargs):
        return self._session

    def save_session(self, _session):
        return None


def _make_client(loop, session):
    app = FastAPI()
    app.include_router(router)
    manager = _FakeManager(loop)
    app.dependency_overrides[get_agent_manager] = lambda: manager
    app.dependency_overrides[get_session_manager] = lambda: _FakeSessionManager(session)
    return TestClient(app)


def _session():
    return SimpleNamespace(
        id="sess-keepalive",
        work_dir="agent:customer",
        scenario_id="first_time",
        messages=[],
        touch=lambda: None,
    )


def test_keepalive_comment_is_emitted_during_slow_generation(monkeypatch):
    """慢响应期间必须出现 `: keepalive` 注释。"""
    monkeypatch.setattr(chat_module, "KEEPALIVE_INTERVAL_SECONDS", 1)
    loop = _SlowLoop(delay=3.0, tokens=["你好，", "我在看包。"])
    client = _make_client(loop, _session())

    started = time.monotonic()
    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"message": "在吗", "session_id": "sess-keepalive"},
    ) as resp:
        assert resp.status_code == 200
        chunks = []
        for raw in resp.iter_lines():
            if raw:
                chunks.append(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    elapsed = time.monotonic() - started

    body = "\n".join(chunks)
    assert ": keepalive" in body, f"慢响应期间没有保活注释：{body[:600]}"
    # 慢响应本身没被误杀，最终仍然正常收尾
    assert "event: done" in body
    assert elapsed >= 3.0


def test_slow_generation_beyond_max_seconds_is_cut_off(monkeypatch):
    """超过单轮总上限必须中断，并给出明确的 error 事件。"""
    monkeypatch.setattr(chat_module, "KEEPALIVE_INTERVAL_SECONDS", 1)
    monkeypatch.setattr(chat_module, "CHAT_MAX_SECONDS", 2)
    loop = _SlowLoop(delay=30.0, tokens=["永远到不了的 token"])
    client = _make_client(loop, _session())

    with client.stream(
        "POST",
        "/api/chat/stream",
        json={"message": "在吗", "session_id": "sess-keepalive"},
    ) as resp:
        assert resp.status_code == 200
        body = "\n".join(
            (raw.decode("utf-8") if isinstance(raw, bytes) else raw)
            for raw in resp.iter_lines()
            if raw
        )

    assert "event: error" in body
    assert "秒仍未完成" in body
