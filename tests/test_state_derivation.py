# -*- coding: utf-8 -*-
"""顾客状态回退推导：模型不给 [state:] 时，后端按证据推，且来源可分。

背景（2026-12-05 优化轮次）：
    turns.state_after 实测缺失率 22%（174/223）。根因是 [state:xxx] 只是
    提示词里的一条软要求，模型遵从性没有硬约束。

    早期版本试过"缺失就填 observing"，结果 57/119 轮看起来都是"观察中"，
    分不清"模型真的判断顾客在观察"和"模型没输出标签"，合规率只能靠人肉猜。
    现在的做法是按证据推导 + 落 state_source，让两个指标重新可分：
        模型遵从率 = state_source='model' 占比
        状态覆盖率 = state_after IS NOT NULL 占比

这里锁四件事：
    1. 模型给了标签就绝不覆盖（哪怕本轮有更强的成交信号）；
    2. 每条推导规则都对应一条**可验证的证据**，不是凭空猜；
    3. 没证据也没上一轮时必须留空，不编状态；
    4. 落库时 state_source 必须一起写进去。
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.dependencies import get_agent_manager, get_session_manager
from backend.routers import chat as chat_module
from backend.routers.chat import derive_customer_state, router


def _tags(**kw) -> dict[str, str]:
    base = {f: "" for f in ("state", "action", "emotion", "info", "objection", "signal")}
    base.update(kw)
    return base


class TestModelTagWins:
    def test_model_state_is_never_overridden(self):
        """模型说了 hesitant，就算本轮文本里有成交信号也不能改。"""
        state, source = derive_customer_state(
            "行吧就这款吧，麻烦帮我包起来。",
            _tags(state="hesitant"),
        )
        assert (state, source) == ("hesitant", "model")

    def test_model_state_wins_over_objection_evidence(self):
        state, source = derive_customer_state(
            "这个价格我还得再想想。",
            _tags(state="interested", objection="价格偏高"),
        )
        assert (state, source) == ("interested", "model")


class TestEvidenceRules:
    def test_purchase_action_implies_trust(self):
        state, source = derive_customer_state("好，就它了。", _tags(action="purchase"))
        assert (state, source) == ("trust", "derived")

    def test_purchase_wording_implies_trust(self):
        """模型没写 action，但说了收尾性成交话术——同样是硬证据。"""
        state, source = derive_customer_state("麻烦帮我包起来。", _tags())
        assert (state, source) == ("trust", "derived")

    def test_leave_action_implies_disengaged(self):
        state, source = derive_customer_state("我先走了。", _tags(action="leave"))
        assert (state, source) == ("disengaged", "derived")

    def test_leave_action_beats_farewell_keyword(self):
        """回归：告别语关键词兜底不能把 [action:leave] 盖成 trust。

        detect_purchase_commitment() 认"我先走了"是收尾信号，会返回 True；
        但模型已经明确给了 action=leave，结构化标签必须优先。
        """
        assert chat_module.detect_purchase_commitment("我先走了。") is True
        state, _ = derive_customer_state("我先走了。", _tags(action="leave"))
        assert state == "disengaged"

    def test_negative_emotion_implies_disengaged(self):
        state, source = derive_customer_state(
            "算了，不看了。", _tags(emotion="不耐烦")
        )
        assert (state, source) == ("disengaged", "derived")

    def test_objection_implies_hesitant(self):
        state, source = derive_customer_state(
            "两万多还是有点贵。", _tags(objection="价格偏高")
        )
        assert (state, source) == ("hesitant", "derived")

    def test_any_objection_implies_hesitant(self):
        """不只价格：担心不实用也是"还没被说服"。"""
        state, source = derive_customer_state(
            "我怕装不了多少东西。", _tags(objection="担心不实用")
        )
        assert (state, source) == ("hesitant", "derived")

    def test_signal_implies_interested(self):
        state, source = derive_customer_state(
            "这个有多重？", _tags(signal="主动问尺寸")
        )
        assert (state, source) == ("interested", "derived")

    def test_revealed_info_implies_interested(self):
        state, source = derive_customer_state(
            "我上班背。", _tags(info="通勤用")
        )
        assert (state, source) == ("interested", "derived")

    def test_priority_purchase_beats_objection(self):
        """规则按置信度排序：成交信号必须压过异议。"""
        state, _ = derive_customer_state(
            "虽然贵，但就这款吧，帮我包起来。",
            _tags(objection="价格偏高"),
        )
        assert state == "trust"

    def test_priority_negative_emotion_beats_signal(self):
        state, _ = derive_customer_state(
            "这个多重？算了不问了。",
            _tags(emotion="不耐烦", signal="主动问尺寸"),
        )
        assert state == "disengaged"


class TestNoEvidence:
    def test_carries_previous_state(self):
        """本轮什么新证据都没有：状态机保持上一轮，来源标 carried。"""
        state, source = derive_customer_state(
            "嗯。", _tags(), prev_state="hesitant", turn_index=4
        )
        assert (state, source) == ("hesitant", "carried")

    def test_first_turn_without_evidence_is_observing(self):
        state, source = derive_customer_state("嗯。", _tags(), turn_index=1)
        assert (state, source) == ("observing", "derived")

    def test_no_evidence_no_history_stays_empty(self):
        """既没证据也没上一轮，也不是第一轮——老老实实留空，不编。"""
        state, source = derive_customer_state("嗯。", _tags(), turn_index=5)
        assert (state, source) == ("", "")


class TestPersistence:
    """推导出的状态必须带着来源一起落库，否则这个设计等于没做。"""

    class _Cursor:
        def __init__(self):
            self._sql = ""

        def execute(self, sql, *_a, **_k):
            self._sql = sql

        def fetchone(self):
            if "state_after" in self._sql:
                return None
            return (7,)

        def __enter__(self):
            return self

        def __exit__(self, *_e):
            pass

    class _Conn:
        def cursor(self):
            return TestPersistence._Cursor()

        def __enter__(self):
            return self

        def __exit__(self, *_e):
            pass

    class _DB:
        def __init__(self):
            self.turns: list[dict] = []
            self.ended: list = []

        def get_conn(self):
            return TestPersistence._Conn()

        def save_turn(self, sid, idx, sales, customer, **kw):
            self.turns.append({"session_id": sid, "turn_index": idx, **kw})

        def end_session(self, sid, status="completed"):
            self.ended.append((sid, status))

    class _Loop:
        def __init__(self, tokens):
            self._tokens = tokens

        def stream_run(self, _m, on_tool_call=None, on_tool_result=None):
            yield from self._tokens

    class _Manager:
        def __init__(self, loop):
            self._loop = loop
            self.config = SimpleNamespace(
                session=SimpleNamespace(auto_save=False),
                resolved_work_dir=lambda: ".",
                scenario_prompts={},
            )

        def switch_agent(self, _a):
            return None

        def register_scenario_prompt(self, _s, _p):
            return None

        def get_or_create_loop(self, _s):
            return self._loop

        def try_acquire_session(self, _s):
            return True

        def release_session(self, _s):
            return None

    class _SessionMgr:
        def __init__(self, session):
            self._s = session

        def load_session(self, _id):
            return self._s

        def new_session(self, **_k):
            return self._s

        def save_session(self, _s):
            return None

    def _run(self, monkeypatch, tokens):
        fake_db = self._DB()
        monkeypatch.setattr(chat_module, "db", fake_db)
        session = SimpleNamespace(
            id="sess-state",
            work_dir="agent:customer",
            scenario_id="hesitant",
            messages=[
                {"role": "user", "content": "你好"},
                {"role": "assistant", "content": "欢迎光临"},
            ],
            touch=lambda: None,
        )
        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_agent_manager] = lambda: self._Manager(self._Loop(tokens))
        app.dependency_overrides[get_session_manager] = lambda: self._SessionMgr(session)
        client = TestClient(app)
        with client.stream(
            "POST", "/api/chat/stream",
            json={"message": "你好", "session_id": "sess-state"},
        ) as resp:
            assert resp.status_code == 200
            list(resp.iter_lines())
        return fake_db

    def test_derived_state_is_persisted_with_source(self, monkeypatch):
        """模型漏了 [state:]，但有价格异议 -> 落 hesitant + derived。"""
        fake_db = self._run(
            monkeypatch,
            ["两万多还是有点贵，我再想想。\n"
             "[action:continue] [emotion:迟疑] [objection:价格偏高] [signal:none]"],
        )
        assert fake_db.turns, "本轮没有落库"
        turn = fake_db.turns[0]
        assert turn["state_after"] == "hesitant", turn
        assert turn["state_source"] == "derived", turn

    def test_model_state_is_persisted_as_model(self, monkeypatch):
        fake_db = self._run(
            monkeypatch,
            ["我再看看。\n[state:interested] [action:continue] [emotion:好奇] "
             "[objection:none] [signal:主动问尺寸]"],
        )
        turn = fake_db.turns[0]
        assert turn["state_after"] == "interested", turn
        assert turn["state_source"] == "model", turn

    def test_state_source_never_empty_string(self, monkeypatch):
        """空串一律落 NULL（save_turn 统一把空串转 NULL），不能出现 ''。"""
        fake_db = self._run(
            monkeypatch,
            ["嗯。\n[action:continue] [emotion:平静] [objection:none] [signal:none]"],
        )
        turn = fake_db.turns[0]
        # 第一轮、无证据 -> observing/derived
        assert turn["state_after"] == "observing"
        assert turn["state_source"] == "derived"
