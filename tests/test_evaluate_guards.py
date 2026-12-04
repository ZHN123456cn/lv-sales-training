"""评价接口的两道闸门：只评一次 + 超时必须断。

缺陷背景（2026-12-04 端到端验收）：
    1. 409 只挡并发，挡不住顺序：第一次评价写库后用户又点一次"结束演练"，
       第二次会**再跑一遍模型**并再写一份报告（实测同一场演练出现
       总分 17.0 与 12.0 两份）。学员不知道该信哪一份。
    2. 评价没有总时长上限：provider 抖动时一次评价跑了 4 次尝试、229s，
       而前端 300s 就放弃——前端弹了超时，后端还在跑并写库。
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.dependencies import get_agent_manager, get_session_manager
from backend.routers import training as training_module
from backend.routers.training import router


class _FakeLoop:
    """替掉 AgentLoop：直接返回固定报告，或按需卡住。"""

    calls = 0
    delay = 0.0

    def __init__(self, **_kwargs):
        self.closed = False

    def run(self, _prompt: str) -> str:
        type(self).calls += 1
        if type(self).delay:
            time.sleep(type(self).delay)
        return "## 演练评估报告\n\n### 综合得分：10 / 50 分\n"

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self) -> None:
        self.messages = [
            {"role": "user", "content": "您好，欢迎光临 LV。"},
            {"role": "assistant", "content": "我想看看包，预算两万左右。"},
        ]


class _FakeSessionManager:
    def load_session(self, _session_id: str) -> _FakeSession:
        return _FakeSession()

    def new_session(self, **_kwargs) -> SimpleNamespace:
        return SimpleNamespace(messages=[], session_id="coach-eval")


class _FakeCoachLLM:
    def close(self) -> None:
        pass


class _FakeManager:
    def __init__(self, deadline: int = 0, busy: bool = False) -> None:
        self.session_manager = _FakeSessionManager()
        self.config = SimpleNamespace(
            llm=SimpleNamespace(deadline=deadline),
        )
        self._busy = busy

    def build_isolated_coach_config(self):
        return {}

    def build_coach_llm(self, _config):
        return _FakeCoachLLM()

    llm = None
    skill_registry = None

    def try_acquire_session(self, _session_id: str) -> bool:
        return not self._busy

    def release_session(self, _session_id: str) -> None:
        pass


class _FakeCursor:
    def __init__(self, fetchone=(7, 3)):
        self._fetchone = fetchone

    def execute(self, *_args, **_kwargs) -> None:
        pass

    def fetchone(self):
        return self._fetchone

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        pass


class _FakeConn:
    def __init__(self, fetchone=(7, 3)):
        self._fetchone = fetchone

    def cursor(self):
        return _FakeCursor(self._fetchone)

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        pass


EXISTING_REPORT = {
    "report_id": 55,
    "session_id": 7,
    "markdown_report": "## 演练评估报告\n\n### 综合得分：12 / 50 分\n",
    "total_score": 12.0,
    "dimension_scores": '{"接待礼仪": 5.0}',
    "strengths": '[{"title": "开场问候规范"}]',
    "weaknesses": None,
    "evidence_quotes": None,
    "rewrite_suggestions": None,
    "growth_summary": "下一轮先问使用场景。",
    "citations": '[{"heading_path": "需求挖掘"}]',
}


def _payload() -> dict:
    return {
        "session_id": "session-test-1",
        "student_name": "张三",
        "student_id": "2023001",
        "scenario_id": "first_time",
    }


@contextmanager
def _make_client(monkeypatch, manager: _FakeManager, reports: list | None = None):
    saved: dict = {}

    @contextmanager
    def fake_get_conn():
        yield _FakeConn()

    monkeypatch.setattr(training_module, "AgentLoop", _FakeLoop)
    monkeypatch.setattr(training_module.db, "get_conn", fake_get_conn)
    monkeypatch.setattr(training_module.db, "end_session", lambda *_a, **_k: None)
    monkeypatch.setattr(
        training_module.db, "get_reports", lambda **_k: list(reports or [])
    )
    monkeypatch.setattr(
        training_module,
        "retrieval_for_evaluation",
        lambda *_a, **_k: {
            "reference_section": "",
            "citations_json": "[]",
            "hits": [],
            "query": "",
            "warning": "",
        },
    )

    def fake_save(*args, **kwargs):
        saved["called"] = True
        return 101

    monkeypatch.setattr(training_module.db, "save_coach_report", fake_save)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_agent_manager] = lambda: manager
    app.dependency_overrides[get_session_manager] = lambda: _FakeSessionManager()
    with TestClient(app) as c:
        c.saved = saved
        yield c


@pytest.fixture(autouse=True)
def _reset_loop_counter():
    _FakeLoop.calls = 0
    _FakeLoop.delay = 0.0
    yield
    _FakeLoop.calls = 0
    _FakeLoop.delay = 0.0


def test_existing_report_is_reused_without_running_the_model(monkeypatch):
    """第二次评价：直接复用旧报告，不跑模型、不写第二份。"""
    manager = _FakeManager()
    with _make_client(monkeypatch, manager, reports=[EXISTING_REPORT]) as client:
        data = client.post("/api/training/evaluate", json=_payload()).json()

        assert _FakeLoop.calls == 0, "已有报告时不该再跑一遍模型"
        assert data["reused"] is True
        assert data["db_report_id"] == 55
        assert "综合得分：12" in data["evaluation"]
        assert data["dimension_scores"] == {"接待礼仪": 5.0}
        assert data["report_structured"]["growth_summary"] == "下一轮先问使用场景。"
        assert client.saved.get("called") is None, "复用时不该再写一条报告"


def test_first_evaluation_writes_report(monkeypatch):
    """没有历史报告时照常跑模型并写库。"""
    manager = _FakeManager()
    with _make_client(monkeypatch, manager, reports=[]) as client:
        data = client.post("/api/training/evaluate", json=_payload()).json()

        assert _FakeLoop.calls == 1
        assert data["reused"] is False
        assert data["db_report_id"] == 101
        assert client.saved.get("called") is True


def test_timeout_returns_504_and_writes_nothing(monkeypatch):
    """超过总时长上限：返回 504，且一条报告都不许落库。"""
    _FakeLoop.delay = 5.0
    manager = _FakeManager(deadline=1)
    with _make_client(monkeypatch, manager, reports=[]) as client:
        resp = client.post("/api/training/evaluate", json=_payload())

        assert resp.status_code == 504, resp.text
        assert "未写入数据库" in resp.json()["detail"]
        assert client.saved.get("called") is None, "超时不该留下半截报告"


def test_concurrent_evaluation_returns_409(monkeypatch):
    """同一场演练并发点两次"结束演练"：第二次必须被 409 挡下。

    409 只挡并发，挡不住顺序（顺序由"已有报告则复用"那层处理）。
    但并发这层一旦失效，两个请求会同时跑模型并各写一份报告——
    学员看到两份分数不同的报告，无从判断该信哪一份。
    """
    manager = _FakeManager(busy=True)
    with _make_client(monkeypatch, manager, reports=[]) as client:
        resp = client.post("/api/training/evaluate", json=_payload())

        assert resp.status_code == 409, resp.text
        assert "正在评估中" in resp.json()["detail"]
        assert _FakeLoop.calls == 0, "被 409 挡下的请求不该跑模型"
        assert client.saved.get("called") is None, "被 409 挡下的请求不该写库"
