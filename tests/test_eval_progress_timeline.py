# -*- coding: utf-8 -*-
"""评价进度时间线：必须记录**每一个**经过的阶段，而不只是当前阶段。

背景（2026-12-05 优化轮次）：
    前端每 1.5s 轮询一次 /training/evaluate/progress，而 evaluating 的
    retrieving / parsing / saving 三个阶段都在 1s 内走完——轮询天然会漏掉。
    结果进度条永远停在"生成报告"，用户分不清"在算"还是"卡死"。

    后端现在保留完整时间线（stages: [{stage,label,at,duration}]），
    前端按时间线点亮已完成阶段。

这里锁四件事：
    1. 每个阶段都要进时间线，包括快到看不见的 parsing / saving；
    2. 同一阶段连续 update 不产生重复条目；
    3. 每个阶段带"持续了多久"；
    4. done / error 也进时间线（前端要能显示"完成"）。
"""
from __future__ import annotations

from backend import eval_progress


def _run():
    sid = "timeline-unit-test"
    eval_progress.start(sid)
    eval_progress.update(sid, "retrieving")
    eval_progress.update(sid, "writing")
    eval_progress.update(sid, "parsing")
    eval_progress.update(sid, "saving")
    eval_progress.finish(sid, ok=True)
    return eval_progress.get(sid)


class TestTimeline:
    def test_every_stage_is_recorded(self):
        snap = _run()
        assert snap is not None
        stages = [s["stage"] for s in snap["stages"]]
        assert stages == [
            "loading", "retrieving", "writing", "parsing", "saving", "done",
        ], stages

    def test_repeated_update_does_not_duplicate(self):
        sid = "timeline-dup"
        eval_progress.start(sid)
        eval_progress.update(sid, "writing")
        eval_progress.update(sid, "writing", detail="还在写")
        eval_progress.update(sid, "writing")
        snap = eval_progress.get(sid)
        stages = [s["stage"] for s in snap["stages"]]
        assert stages == ["loading", "writing"], stages

    def test_each_stage_has_label_and_duration(self):
        snap = _run()
        for s in snap["stages"]:
            assert s["label"], s
            assert s["duration"] is not None, s
            # duration 不能是负数（乱序 update 会算出负值）
            assert s["duration"] >= 0, s

    def test_offsets_are_monotonic(self):
        snap = _run()
        ats = [s["at"] for s in snap["stages"]]
        assert ats == sorted(ats), ats

    def test_final_stage_is_done(self):
        snap = _run()
        assert snap["stage"] == "done"
        assert snap["done"] is True
        assert snap["ok"] is True

    def test_error_is_recorded(self):
        sid = "timeline-err"
        eval_progress.start(sid)
        eval_progress.update(sid, "writing")
        eval_progress.finish(sid, ok=False, detail="超时")
        snap = eval_progress.get(sid)
        assert snap["stage"] == "error"
        assert snap["ok"] is False
        assert [s["stage"] for s in snap["stages"]][-1] == "error"

    def test_unknown_session_returns_none(self):
        assert eval_progress.get("never-started-session") is None

    def test_stages_default_present_for_old_entries(self):
        """进度条目在改动前就存在内存里（进程没重启），不能因为没有
        history 字段就崩——get() 必须容错。"""
        sid = "timeline-legacy"
        eval_progress.start(sid)
        # 模拟老条目：直接改内部结构，抹掉 history
        eval_progress._progress[sid].pop("history", None)
        snap = eval_progress.get(sid)
        assert snap is not None
        assert snap["stages"] == []
        assert snap["stage"] == "loading"
