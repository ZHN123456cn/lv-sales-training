"""教练评价的阶段进度。

评价是一次长耗时调用：实测 39s / 73.6s / 229s，provider 抖动时能到 300s
（后端总闸门 llm.deadline）。此前前端只有一个"教练正在分析你的表现"的转圈，
用户既不知道卡在哪一步，也不知道还要等多久——这是最容易被当成"卡死"的地方。

这里把**真实**的执行阶段记在内存里，前端轮询取：

    loading    加载对话历史
    retrieving 检索知识库切片
    writing    教练生成报告   <- 占 95% 以上耗时
    parsing    解析报告并核对总分
    saving     写入 MySQL
    done / error

不落库：进度是瞬时状态，会话结束就没有意义了。
进程重启后残留的条目由 `sweep()` 清掉——宁可少一条进度，也不要把
上一场演练的阶段显示给下一场。
"""
from __future__ import annotations

import threading
import time
from typing import Any

_lock = threading.Lock()
_progress: dict[str, dict[str, Any]] = {}

# 超过这个秒数还没人再来看的进度条目视为过期（分钟级）
_TTL_SECONDS = 30 * 60

STAGE_LABELS: dict[str, str] = {
    "loading": "加载对话历史",
    "retrieving": "检索知识库参考资料",
    "writing": "教练正在生成评价报告",
    "parsing": "解析报告并核对总分",
    "saving": "写入数据库",
    "done": "完成",
    "error": "失败",
}


def sweep() -> None:
    """清掉过期条目。"""
    now = time.time()
    with _lock:
        for key in [k for k, v in _progress.items() if now - v["started_at"] > _TTL_SECONDS]:
            _progress.pop(key, None)


def start(session_id: str) -> None:
    """开始记录一场评价的进度。"""
    sweep()
    with _lock:
        now = time.time()
        _progress[session_id] = {
            "session_id": session_id,
            "stage": "loading",
            "detail": "",
            "started_at": now,
            "updated_at": now,
            "done": False,
            "ok": None,
            # 阶段时间线：每个阶段进入的时刻（相对 started_at 的秒数）。
            # 只留"当前阶段"是不够的——前端 1.5s 轮询一次，而 retrieving /
            # parsing / saving 都在 1s 内走完，轮询天然会漏掉它们，
            # 用户看到的进度条就永远停在"生成报告"。
            "history": [{"stage": "loading", "at": 0.0}],
        }


def update(session_id: str, stage: str, detail: str = "") -> None:
    """推进到某个阶段。"""
    with _lock:
        item = _progress.get(session_id)
        if item is None:
            # 进度还没 start（比如 start 失败）——补一条，避免前端拿到 null。
            item = {
                "session_id": session_id,
                "started_at": time.time(),
                "done": False,
                "ok": None,
                "history": [],
            }
            _progress[session_id] = item
        now = time.time()
        history = item.setdefault("history", [])
        if not history or history[-1]["stage"] != stage:
            history.append({
                "stage": stage,
                "at": round(now - item["started_at"], 2),
            })
        item["stage"] = stage
        item["detail"] = detail
        item["updated_at"] = now


def finish(session_id: str, ok: bool = True, detail: str = "") -> None:
    """标记结束。"""
    with _lock:
        item = _progress.get(session_id)
        if item is None:
            return
        now = time.time()
        history = item.setdefault("history", [])
        final_stage = "done" if ok else "error"
        if not history or history[-1]["stage"] != final_stage:
            history.append({
                "stage": final_stage,
                "at": round(now - item["started_at"], 2),
            })
        item["stage"] = final_stage
        item["detail"] = detail
        item["done"] = True
        item["ok"] = ok
        item["updated_at"] = now


def get(session_id: str) -> dict[str, Any] | None:
    """取当前进度快照（带已耗时秒数）。"""
    with _lock:
        item = _progress.get(session_id)
        if item is None:
            return None
        elapsed = time.time() - item["started_at"]
        history = item.get("history") or []
        # 每个阶段补上"持续了多久"：下一阶段的进入时刻减本阶段的进入时刻。
        # 最后一个阶段（当前阶段或 done/error）用 elapsed 收尾。
        stages = []
        for i, h in enumerate(history):
            next_at = history[i + 1]["at"] if i + 1 < len(history) else round(elapsed, 2)
            stages.append({
                "stage": h["stage"],
                "label": STAGE_LABELS.get(h["stage"], h["stage"]),
                "at": h["at"],
                "duration": round(max(0.0, next_at - h["at"]), 2),
            })
        return {
            "session_id": item["session_id"],
            "stage": item["stage"],
            "label": STAGE_LABELS.get(item["stage"], item["stage"]),
            "detail": item.get("detail", ""),
            "elapsed": round(elapsed, 1),
            "done": item.get("done", False),
            "ok": item.get("ok"),
            "stages": stages,
        }
