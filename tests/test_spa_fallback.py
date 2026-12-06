# -*- coding: utf-8 -*-
"""SPA 回退与 API 404 的边界。

背景（2026-12-06 优化轮次 4）：
    后端把 `frontend/dist` 挂成静态站点，末尾加了一条
    `GET /{full_path:path}` 全匹配回退，用来让 Vue Router 的前端路由
    刷新时也能拿到 index.html。

    问题是这条回退**不分 API 与非 API**。于是：
      - URL 拼错   → /api/traine  → 200 + 一坨 HTML
      - 方法用错   → GET /api/knowledge/search（它其实是 POST）
                                     → 200 + 一坨 HTML

    前端拿到 HTML 后 res.json() 抛 "Unexpected token '<'，真正的错因
    （URL 写错了 / 方法用错了）被埋掉，排查时第一眼看到的是"后端崩了"。

    这里锁住：
      1. 拼错的 API 路径 → 404 + JSON，而不是 200 + HTML；
      2. 方法用错的 API 路径 → 同样 404 + JSON；
      3. 非 API 路径仍然回 index.html（前端路由刷新不能坏）；
      4. dist 目录不存在时不挂载，不抛异常。
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.spa import register_spa


def _dist(tmp_path):
    """造一个最小的 dist 目录。"""
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "assets" / "index.js").write_text("console.log(1)", encoding="utf-8")
    (dist / "index.html").write_text("<html><body>spa</body></html>", encoding="utf-8")
    return dist


def _client(tmp_path):
    app = FastAPI()

    @app.post("/api/knowledge/search")
    async def search():
        return {"ok": True}

    assert register_spa(app, _dist(tmp_path)) is True
    # 不用 with：避免触发 lifespan（本用例不关心启动流程）
    return TestClient(app)


def test_typo_api_path_returns_json_404(tmp_path):
    r = _client(tmp_path).get("/api/traine")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
    assert "接口不存在" in r.json()["detail"]


def test_wrong_method_on_api_path_returns_json_404(tmp_path):
    """GET 打到一个只支持 POST 的接口：以前回 index.html，现在回 404。"""
    r = _client(tmp_path).get("/api/knowledge/search")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")


def test_correct_method_still_works(tmp_path):
    """回归：正常调 API 不能被这条规则误伤。"""
    r = _client(tmp_path).post("/api/knowledge/search")
    assert r.status_code == 200
    assert r.json() == {"ok": True}


def test_spa_route_still_returns_index(tmp_path):
    """回归：前端路由刷新仍要拿到 index.html。"""
    r = _client(tmp_path).get("/report/123")
    assert r.status_code == 200
    assert "spa" in r.text


def test_static_asset_is_served(tmp_path):
    """回归：/assets 下的构建产物照常返回。"""
    r = _client(tmp_path).get("/assets/index.js")
    assert r.status_code == 200
    assert "console.log" in r.text


def test_missing_dist_is_not_registered(tmp_path):
    """dist 不存在时（CI 里前端还没构建）不挂载，也不抛异常。"""
    app = FastAPI()
    assert register_spa(app, tmp_path / "no-such-dist") is False
    client = TestClient(app)
    # 没有回退路由时，FastAPI 自己的 404 也是 JSON
    r = client.get("/api/anything")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")
