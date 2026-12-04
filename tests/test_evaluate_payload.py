"""教练评估接口的响应体必须带结构化结果。

缺陷背景：report_parser 早已能把五维分数解析出来并落库，但 /evaluate 的响应体里
只有一坨 markdown —— 前端拿不到 dimension_scores，只能把整篇报告当纯文本贴出来。
于是"五维分数解析出来了"只在 SQL 里成立，界面和用户都看不见，更没法核对。

这里用真实路由 + 假 AgentLoop 走一遍：只替换模型调用、检索、数据库，其余按生产
路径执行，断言响应体里确实有 dimension_scores 和四段结构化内容。
"""

from __future__ import annotations

from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.dependencies import get_agent_manager, get_session_manager
from backend.routers import training as training_module
from backend.routers.training import router

REPORT = """## 演练评估报告

### 综合得分：20 / 50 分

| 评价维度 | 得分 | 简评 |
|---------|------|------|
| 接待礼仪 | 5/10 | 有基本问候 |
| 需求挖掘 | 3/10 | 未主动询问 |
| 产品知识 | 3/10 | 缺少系列说明 |
| 销售技巧 | 4/10 | 未回应预算异议 |
| 沟通表达 | 5/10 | 语言简洁 |

### 亮点
1. **开场问候规范**：主动起身问好，语速平稳。

### 待改进
1. **需求挖掘缺失**：只问了一句预算。

   - **问题**：没有问使用场景，只回了一句“这款卖得很好”，直接推了 Neverfull。
   - **建议**：先问场景，再给包型。
   - **示范话术**

     > 请问您平时是通勤用，还是出席晚宴多一些？

### 成长总结
本轮动作完整但缺少追问，下一轮先把"谁用、什么场合"问清。
"""


class _FakeLoop:
    """替掉 AgentLoop：不调模型，直接给出固定报告。"""

    def __init__(self, **_kwargs):
        self.closed = False

    def run(self, _prompt: str) -> str:
        return REPORT

    def close(self) -> None:
        self.closed = True


class _FakeSession:
    def __init__(self) -> None:
        self.messages = [
            {"role": "user", "content": "您好，欢迎光临 LV。"},
            {"role": "assistant", "content": "我想看看包，预算两万左右。"},
            {"role": "user", "content": "好的，这款 Neverfull 卖得很好。"},
            {"role": "assistant", "content": "还有别的吗？"},
        ]


class _FakeSessionManager:
    def load_session(self, _session_id: str) -> _FakeSession:
        return _FakeSession()

    def new_session(self, **_kwargs) -> SimpleNamespace:
        return SimpleNamespace(messages=[], session_id="coach-eval")


class _FakeManager:
    def __init__(self) -> None:
        self.session_manager = _FakeSessionManager()

    def build_isolated_coach_config(self):
        return {}

    def build_coach_llm(self, _config):
        """教练评价现在用独立的 LLMClient（超时段落独立），替身只要能给个能关的壳。"""
        return _FakeCoachLLM()

    llm = None
    skill_registry = None

    def try_acquire_session(self, _session_id: str) -> bool:
        return True

    def release_session(self, _session_id: str) -> None:
        pass


class _FakeCoachLLM:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _FakeCursor:
    def execute(self, *_args, **_kwargs) -> None:
        pass

    def fetchone(self):
        return (7, 3)  # db_session_id, trainee_id

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        pass


class _FakeConn:
    def cursor(self):
        return _FakeCursor()

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> None:
        pass


@pytest.fixture
def client(monkeypatch):
    saved: dict = {}

    @contextmanager
    def fake_get_conn():
        yield _FakeConn()

    monkeypatch.setattr(training_module, "AgentLoop", _FakeLoop)
    monkeypatch.setattr(training_module.db, "get_conn", fake_get_conn)
    monkeypatch.setattr(training_module.db, "end_session", lambda *_a, **_k: None)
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
        saved["structured"] = kwargs.get("structured")
        saved["total_score"] = args[4] if len(args) > 4 else kwargs.get("total_score")
        return 101

    monkeypatch.setattr(training_module.db, "save_coach_report", fake_save)

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_agent_manager] = lambda: _FakeManager()
    app.dependency_overrides[get_session_manager] = lambda: _FakeSessionManager()
    with TestClient(app) as c:
        c.saved = saved  # 便于断言落库参数
        yield c


def _payload() -> dict:
    return {
        "session_id": "session-test-1",
        "student_name": "张三",
        "student_id": "2023001",
        "scenario_id": "first_time",
    }


def test_response_carries_dimension_scores(client):
    resp = client.post("/api/training/evaluate", json=_payload())
    assert resp.status_code == 200, resp.text
    data = resp.json()

    scores = data["dimension_scores"]
    assert set(scores) == {"接待礼仪", "需求挖掘", "产品知识", "销售技巧", "沟通表达"}
    assert scores["接待礼仪"] == 5.0
    assert sum(scores.values()) == 20.0  # 与校正后的总分一致


def test_response_carries_structured_sections(client):
    data = client.post("/api/training/evaluate", json=_payload()).json()
    st = data["report_structured"]

    assert st["growth_summary"].startswith("本轮动作完整")
    assert st["strengths"][0]["title"] == "开场问候规范"
    assert st["weaknesses"][0]["problem"] == "需求挖掘缺失"
    assert st["weaknesses"][0]["suggestion"]
    assert any("通勤用" in d for d in st["rewrite_suggestions"])
    assert any("这款卖得很好" in q for q in st["evidence_quotes"])


def test_db_receives_same_scores_as_response(client):
    """响应与落库必须同源，否则界面显示的分数和库里的不是一回事。"""
    data = client.post("/api/training/evaluate", json=_payload()).json()
    stored = client.saved["structured"]

    assert stored["dimension_scores"] == data["dimension_scores"]
    assert client.saved["total_score"] == 20.0
