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
        _progress[session_id] = {
            "session_id": session_id,
            "stage": "loading",
            "detail": "",
            "started_at": time.time(),
            "updated_at": time.time(),
            "done": False,
            "ok": None,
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
            }
            _progress[session_id] = item
        item["stage"] = stage
        item["detail"] = detail
        item["updated_at"] = time.time()


def finish(session_id: str, ok: bool = True, detail: str = "") -> None:
    """标记结束。"""
    with _lock:
        item = _progress.get(session_id)
        if item is None:
            return
        item["stage"] = "done" if ok else "error"
        item["detail"] = detail
        item["done"] = True
        item["ok"] = ok
        item["updated_at"] = time.time()


def get(session_id: str) -> dict[str, Any] | None:
    """取当前进度快照（带已耗时秒数）。"""
    with _lock:
        item = _progress.get(session_id)
        if item is None:
            return None
        elapsed = time.time() - item["started_at"]
        return {
            "session_id": item["session_id"],
            "stage": item["stage"],
            "label": STAGE_LABELS.get(item["stage"], item["stage"]),
            "detail": item.get("detail", ""),
            "elapsed": round(elapsed, 1),
            "done": item.get("done", False),
            "ok": item.get("ok"),
        }
