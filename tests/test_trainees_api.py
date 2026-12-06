# -*- coding: utf-8 -*-
"""学员列表接口 /api/trainees。

背景（2026-12-05 优化轮次）：
    优化前根本没有学员列表接口——GET /api/trainees 命中前端 SPA 的
    index.html 回退（200 + HTML），想查历史学员只能逐个姓名调
    /sessions/trainee/{name}/reports。培训管理员连"一共多少人、哪个班、
    谁没练过"都看不到。

这里锁住：
    1. 列表带齐训练概况（场次 / 完成数 / 报告数 / 最近得分 / 最近练习时间）；
    2. 按班级和关键字筛选生效；
    3. 没筛选条件时返回全部学员；
    4. DB 出错时返回 503 而不是 500 堆栈。
"""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.routers import trainees as trainees_module
from backend.routers.trainees import router


def _row(**kw):
    base = {
        "trainee_id": 1,
        "name": "张三",
        "student_id": "S001",
        "class_name": "2026 销售 3 班",
        "created_at": "2026-12-01 10:00:00",
        "session_count": 3,
        "completed_count": 3,
        "active_count": 0,
        "last_started_at": "2026-12-05 17:50:50",
        "report_count": 3,
        "latest_score": 17.0,
        "latest_report_id": 39,
        "latest_report_at": "2026-12-05 17:52:30",
    }
    base.update(kw)
    return base


@pytest.fixture()
def client(monkeypatch):
    app = FastAPI()
    app.include_router(router)
    calls: list[dict] = []

    def _fake_list_trainees(limit=200, class_name="", keyword=""):
        calls.append({"limit": limit, "class_name": class_name, "keyword": keyword})
        rows = [_row()]
        if class_name:
            rows = [r for r in rows if r["class_name"] == class_name]
        if keyword:
            rows = [
                r for r in rows
                if keyword in r["name"] or keyword in (r["student_id"] or "")
            ]
        return rows

    monkeypatch.setattr(trainees_module.db, "list_trainees", _fake_list_trainees)
    monkeypatch.setattr(
        trainees_module.db,
        "list_classes",
        lambda: [{"class_name": "2026 销售 3 班", "trainee_count": 1}],
    )
    with TestClient(app) as c:
        c.calls = calls  # type: ignore[attr-defined]
        yield c


class TestListTrainees:
    def test_returns_overview_fields(self, client):
        resp = client.get("/api/trainees")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["total"] == 1
        t = body["trainees"][0]
        for field in (
            "trainee_id", "name", "student_id", "class_name",
            "session_count", "completed_count", "report_count",
            "latest_score", "last_started_at",
        ):
            assert field in t, f"缺少字段 {field}: {t}"

    def test_filter_by_class(self, client):
        resp = client.get("/api/trainees", params={"class_name": "2026 销售 3 班"})
        assert resp.status_code == 200
        assert resp.json()["total"] == 1
        assert client.calls[-1]["class_name"] == "2026 销售 3 班"

    def test_filter_by_keyword(self, client):
        resp = client.get("/api/trainees", params={"keyword": "张"})
        assert resp.status_code == 200
        assert client.calls[-1]["keyword"] == "张"

    def test_no_filter_returns_all(self, client):
        resp = client.get("/api/trainees")
        assert resp.status_code == 200
        assert client.calls[-1]["class_name"] == ""
        assert client.calls[-1]["keyword"] == ""

    def test_limit_is_forwarded(self, client):
        client.get("/api/trainees", params={"limit": 10})
        assert client.calls[-1]["limit"] == 10

    def test_limit_out_of_range_rejected(self, client):
        assert client.get("/api/trainees", params={"limit": 0}).status_code == 422
        assert client.get("/api/trainees", params={"limit": 99999}).status_code == 422

    def test_db_failure_returns_503(self, monkeypatch):
        app = FastAPI()
        app.include_router(router)

        def _boom(*_a, **_k):
            raise RuntimeError("MySQL 不可用")

        monkeypatch.setattr(trainees_module.db, "list_trainees", _boom)
        with TestClient(app) as c:
            resp = c.get("/api/trainees")
        assert resp.status_code == 503, resp.text
        assert "MySQL 不可用" in resp.json()["detail"]


class TestClasses:
    def test_classes_endpoint(self, client):
        resp = client.get("/api/trainees/classes")
        assert resp.status_code == 200, resp.text
        classes = resp.json()["classes"]
        assert classes[0]["class_name"] == "2026 销售 3 班"
        assert classes[0]["trainee_count"] == 1
