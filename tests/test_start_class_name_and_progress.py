"""开场接口的班级字段 + 评价进度。

两件事的共同点：它们都是"加字段/加接口"这种看起来不会出错、
实际上最容易把别的链路带崩的改动。

1. class_name 端到端
    DB 一直有 sales_trainees.class_name 这一列，upsert_trainee 也一直写它，
    但报名表单没有输入口，所以全库 34/36 条为 NULL——按班级统计根本做不了。
    现在把它接进来：表单 -> /training/start -> upsert_trainee -> 查询接口回显。

   回归原因（2026-12-04 实际踩到）：给 /training/start 加字段时，
    一行 eval_progress.start(req.session_id) 被贴进了 start_training——
    而 TrainingStartRequest 根本没有 session_id 这个字段，于是
    POST /api/training/start 直接 500。之所以没人发现，是因为
    **没有任何测试打过 /api/training/start**。本文件补上这个洞。

2. /training/evaluate/progress
    评价是 40-300s 的长调用，前端要能问"跑到哪一步了"。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import database as db
from backend import eval_progress
from backend.dependencies import get_agent_manager, get_session_manager
from backend.routers.sessions import router as sessions_router
from backend.routers.training import router as training_router


class _FakeLLM:
    def chat_blocking(self, messages):
        return SimpleNamespace(content="（点头）好的，欢迎光临。")


class _FakeManager:
    def __init__(self):
        self.llm = _FakeLLM()
        self.switched_to = None
        self.scenario_prompts = {}

    def switch_agent(self, name: str) -> None:
        self.switched_to = name

    def register_scenario_prompt(self, scenario_id: str, prompt: str) -> None:
        self.scenario_prompts[scenario_id] = prompt


class _FakeSession:
    def __init__(self):
        self.messages = []
        self.session_id = "sess-1"
        self.id = "sess-1"

    def touch(self) -> None:
        pass


class _FakeSessionManager:
    def __init__(self):
        self.saved = []

    def new_session(self, **_kwargs):
        return _FakeSession()

    def save_session(self, session) -> None:
        self.saved.append(session)


@pytest.fixture()
def client(monkeypatch):
    app = FastAPI()
    app.include_router(training_router)
    app.include_router(sessions_router)

    manager = _FakeManager()
    session_mgr = _FakeSessionManager()
    app.dependency_overrides[get_agent_manager] = lambda: manager
    app.dependency_overrides[get_session_manager] = lambda: session_mgr

    # DB 全部换成假的：这些用例关心的是"字段有没有传到位"，
    # 不该在真库里造垃圾数据。
    captured: dict = {}

    def _fake_upsert(name, student_id="", class_name=""):
        captured["name"] = name
        captured["student_id"] = student_id
        captured["class_name"] = class_name
        return {"trainee_id": 1, "name": name, "student_id": student_id,
                "class_name": class_name}

    monkeypatch.setattr(db, "upsert_trainee", _fake_upsert)
    monkeypatch.setattr(db, "expire_stale_sessions", lambda _m: 0)
    monkeypatch.setattr(db, "get_customer_profile", lambda _sid: None)
    monkeypatch.setattr(db, "next_attempt_no", lambda *_a: 1)
    monkeypatch.setattr(db, "create_session", lambda *_a: 42)
    monkeypatch.setattr(db, "get_trainee", lambda _n: {
        "trainee_id": 1,
        "name": captured.get("name", ""),
        "student_id": captured.get("student_id", ""),
        "class_name": captured.get("class_name", ""),
    })
    monkeypatch.setattr(db, "get_reports", lambda **kwargs: [])

    with TestClient(app) as c:
        c.captured = captured  # type: ignore[attr-defined]
        yield c


def test_start_sends_class_name_to_db(client):
    """班级要从请求一路传到 upsert_trainee。"""
    resp = client.post("/api/training/start", json={
        "student_name": "张三",
        "student_id": "S001",
        "class_name": "2026 销售 3 班",
        "scenario_id": "hesitant",
    })
    assert resp.status_code == 200, resp.text
    assert client.captured["class_name"] == "2026 销售 3 班"
    assert client.captured["student_id"] == "S001"


def test_start_without_class_name_still_works(client):
    """不填班级（老表单）不能报错——字段是可选的。"""
    resp = client.post("/api/training/start", json={
        "student_name": "李四",
        "student_id": "S002",
        "scenario_id": "hesitant",
    })
    assert resp.status_code == 200, resp.text
    assert client.captured["class_name"] == ""


def test_trainee_reports_endpoint_echoes_class_name(client):
    """查询接口要能把班级回显出来，否则前端还是显示不出来。"""
    client.post("/api/training/start", json={
        "student_name": "王五",
        "student_id": "S003",
        "class_name": "2026 销售 7 班",
        "scenario_id": "hesitant",
    })
    resp = client.get("/api/sessions/trainee/王五/reports")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["trainee"]["class_name"] == "2026 销售 7 班"
    assert body["trainee"]["student_id"] == "S003"


def test_progress_endpoint_idle_for_unknown_session(client):
    resp = client.get("/api/training/evaluate/progress?session_id=nope")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["stage"] == "idle"
    assert body["done"] is False


def test_progress_tracks_stages():
    """阶段推进要能被读出来，done 后 ok=True。"""
    sid = "unit-test-session"
    eval_progress.start(sid)
    snapshot = eval_progress.get(sid)
    assert snapshot is not None
    assert snapshot["stage"] == "loading"
    assert snapshot["done"] is False

    eval_progress.update(sid, "writing")
    assert eval_progress.get(sid)["stage"] == "writing"
    assert eval_progress.get(sid)["label"]

    eval_progress.finish(sid, ok=True)
    snapshot = eval_progress.get(sid)
    assert snapshot["stage"] == "done"
    assert snapshot["done"] is True
    assert snapshot["ok"] is True
