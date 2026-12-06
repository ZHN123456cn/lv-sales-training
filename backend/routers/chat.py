"""
聊天路由：SSE 流式对话接口。

POST /api/chat/stream
  Request:  {"session_id": "可选", "message": "用户消息"}
  Response: text/event-stream
    event: token       data: {"content": "..."}
    event: tool_call   data: {"name": "...", "arguments": {...}}
    event: tool_result data: {"name": "...", "result": "..."}
    event: done        data: {"session_id": "..."}
    event: error       data: {"message": "..."}

并发保护：同一 session 同时只能处理一个请求（busy 锁）。
"""

from __future__ import annotations

import json
import logging
import os
import queue
import re
import threading
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from agent.loop import ToolCallEvent, ToolResultEvent
from agent.session import Session, SessionManager

from .. import database as db
from ..core.agent_manager import AgentManager
from ..dependencies import get_agent_manager, get_session_manager
from ..training_scenarios import build_scenario_brief, get_scenario

router = APIRouter(prefix="/api/chat", tags=["chat"])
logger = logging.getLogger(__name__)

# 顾客决定购买时的兜底信号。IDENTITY.md 要求顾客在末尾输出 [[END_TRAINING]]，
# 但模型偶尔不遵守（标记缺失或跨 token 被吞）。这里在**后端完整文本**上做一次
# 兜底判定——后端看到的是全量 token，不存在前端逐片段检测被切断的问题。
END_TRAINING_MARKER = "[[END_TRAINING]]"

# SSE 保活间隔（秒）与单轮对话总上限（秒）。
#
# 为什么需要保活：后端的"流式"其实是**假流式**——LLMClient 的
# _StreamingLLMResponse 会先把整个响应读完再逐 chunk 回放，所以从
# 用户点下发送到第一个 token 出现之间，链路上一个字节都没有。实测
# 单轮对话要 82s 甚至 153s，这段时间前端的空闲看门狗（130s）会把一次
# 正常的慢回答判成"服务端无响应"。发一条 SSE 注释（以 ':' 开头，浏览器
# 与前端解析器都会忽略）就能让链路保持活着。
#
# 总上限必须小于前端的单轮总超时（300s），否则前端先放弃、后端还在跑。
KEEPALIVE_INTERVAL_SECONDS = 15
CHAT_MAX_SECONDS = 240
# 单场演练的最大轮数，超过后由后端自动收口会话。
#
# 为什么需要上限：顾客买不买是顾客的决定，但顾客**一直不买**也是可能的
# （人设本来就是来比价、来犹豫的）。没有上限时这类会话永远停在 active，
# 实测库里滞留了 9 场，最老的 25 小时——学员分不清"我练完没有"，统计也失真。
# 成交优先收口；没成交但轮数用满了，也收口并照样出教练报告。
AUTO_END_MAX_TURNS = int(os.getenv("TRAINING_MAX_TURNS", "20"))
# 只用「明确决策语句」做兜底，不用裸词"包起来"——否则"包起来是什么意思？"
# 这类询价/理解性问题会误判，过早结束演练。
# 只用「收尾性」成交话术：意向表达（如"我想买就趁现在"）不算，
# 否则客户还在看货就会被过早结束演练。精确触发仍靠 [[END_TRAINING]] 标记。
_PURCHASE_SIGNALS = (
    "帮我包起来", "包起来吧", "就这款吧", "就这只吧", "就买这个",
    "我买了", "我就要这个", "决定了", "刷信用卡", "刷卡吧",
    "开票吧", "那就定这只", "就它了", "那我走了", "拿全新的看看",
)

# 收尾性结束语：客户用这些话表示本次演练已结束。与成交信号分开列出，
# 便于单独维护和质检；两者任一命中即触发 endPractice。
_FAREWELL_SIGNALS = (
    "明天见", "回头见", "下次见", "改天见", "回头联系", "再联系",
    "先走了", "我先走了", "那我走了", "我回去了", "先回去了",
    "今天就到这", "今天先这样", "就这样吧", "先这样吧",
    "拜拜", "再见", "goodbye", "see you",
)


def detect_purchase_commitment(text: str) -> bool:
    """判断顾客文本里是否含明确成交/收尾信号（标记本身或话术兜底）。"""
    if not text:
        return False
    upper = text.upper()
    if END_TRAINING_MARKER.upper() in upper:
        return True
    # 结构化协议优先：模型给出 action 就直接采信，比关键词更准
    if parse_customer_tags(text).get("action", "").lower() in ("purchase", "leave"):
        return True
    if any(signal in text for signal in _PURCHASE_SIGNALS):
        return True
    # 结束语要求出现在句末或独立成句，避免"明天见不到"这类否定句误判
    for signal in _FAREWELL_SIGNALS:
        idx = text.rfind(signal)
        if idx >= 0:
            tail = text[idx + len(signal):].strip(" 。！!，,~～\n\t")
            if not tail:
                return True
    return False


# ---------------------------------------------------------------------------
# 顾客状态回退推导
# ---------------------------------------------------------------------------
# 为什么需要：turns.state_after 的缺失率实测 22%（174/223 有值）。根因是
# 顾客 Agent 偶尔不输出 [state:xxx] 那一行——它只是提示词里的一条软要求，
# 模型遵从性没有硬约束。
#
# 为什么不能像早期那样"缺失就填 observing"：那样 57/119 轮看起来都是
# "观察中"，无法区分"模型真的判断顾客在观察"和"模型没输出标签"，合规率
# 只能靠人肉猜。所以这里做的是**按证据推导**，并且把来源写进 state_source：
#     model    模型自己给了 [state:xxx]（唯一完全可信的来源）
#     derived  本轮有明确证据（成交信号 / 异议 / 透露需求 / 情绪），按规则推出
#     carried  本轮没有任何新证据，沿用上一轮状态（状态机本来就该有保持）
#     NULL     既没证据也没上一轮——老老实实留空，不编
#
# 三个来源在库里可分，统计"模型遵从率"时只看 model 占比即可，
# 不会再出现"分不清是推断还是模型说的"。
STATE_VOCAB = ("observing", "interested", "hesitant", "trust", "disengaged")

# 情绪到状态的映射：只有明确负向情绪才推翻其他证据。
_DISENGAGED_EMOTIONS = ("不耐烦", "不满", "生气", "烦躁", "反感", "失望")

# 价格类异议关键词。异议本身已经足够推出 hesitant，但把价格类单独标出来
# 是为了让日志能看出"这是价格犹豫"而不是泛泛的犹豫。
_PRICE_KEYWORDS = ("贵", "价格", "预算", "便宜", "性价比", "多少钱", "超预算")


def derive_customer_state(
    text: str,
    tags: dict[str, str],
    prev_state: str = "",
    turn_index: int = 0,
) -> tuple[str, str]:
    """模型没给 [state:] 时，按本轮证据推导顾客状态。

    返回 (state, source)。source 取 model / derived / carried / ""（未知）。
    规则按置信度从高到低排，先命中的胜出——成交信号比异议强，
    异议比"透露了需求"强，因为越靠后的规则越接近"没有证据"。
    """
    if tags.get("state"):
        return tags["state"], "model"

    action = (tags.get("action") or "").lower()
    emotion = tags.get("emotion") or ""
    objection = tags.get("objection") or ""
    signal = tags.get("signal") or ""
    info = tags.get("info") or ""

    # 1) 成交 / 离场：最硬的证据，直接定终态。
    #
    # 结构化标签必须排在关键词兜底**前面**：detect_purchase_commitment() 里的
    # 告别语（"我先走了"）会让 [action:leave] 的离场被误判成 trust。
    # 判定原则和 detect_purchase_commitment 自己的注释一致——
    # "模型给出 action 就直接采信，比关键词更准"。
    if action == "purchase":
        return "trust", "derived"
    if action == "leave":
        return "disengaged", "derived"
    if detect_purchase_commitment(text):
        return "trust", "derived"

    # 2) 明确负向情绪：顾客已经不想聊了。
    if any(e in emotion for e in _DISENGAGED_EMOTIONS):
        return "disengaged", "derived"

    # 3) 有异议 = 还没被说服。价格异议是门店最常见的一种，单独记日志。
    if objection:
        if any(k in objection for k in _PRICE_KEYWORDS):
            logger.info("顾客状态推导：价格异议 -> hesitant（objection=%s）", objection)
        return "hesitant", "derived"

    # 4) 主动问 / 透露需求 = 参与度在上升。
    if signal or info:
        return "interested", "derived"

    # 5) 本轮没有任何新证据：状态机保持上一轮。
    if prev_state:
        return prev_state, "carried"

    # 6) 第一轮、什么证据都没有：顾客刚进门，按人设只能是"观察"。
    if turn_index <= 1:
        return "observing", "derived"

    return "", ""


# ---------------------------------------------------------------------------
# 顾客状态标签协议
#
# 客户 Agent 在台词后输出一行结构化标记：
#   [state:interested] [action:continue] [emotion:好奇] [info:通勤用|怕显老]
#   [objection:价格偏高] [signal:主动问尺寸]
# 后端负责两件事：① 流式输出时把标记剥掉，不让学员看到；② 解析入库到 turns 表。
# ---------------------------------------------------------------------------
TAG_FIELDS = ("state", "action", "emotion", "info", "objection", "signal")
# 只认白名单字段名，避免把正文里正常的 [1]、[备注] 之类当成标记
_TAG_RE = re.compile(r"\[(" + "|".join(TAG_FIELDS) + r")\s*:\s*([^\]]*)\]", re.I)
_END_MARKER_RE = re.compile(r"\[\[\s*END_TRAINING\s*\]\]", re.I)
# 单个数据标签的合理最大长度，超过这个长度还没闭合就当成正文
_MAX_TAG_LEN = 80
# "无" 的各种写法，统一归一成空串
_EMPTY_VALUES = {"", "none", "null", "n/a", "na", "无", "-", "—"}


def parse_customer_tags(text: str) -> dict[str, str]:
    """从顾客完整回复里解析状态标签，返回六个字段（缺失为空串）。

    同一字段出现多次时：info 合并（| 分隔），其余取首次出现的值。
    """
    result: dict[str, str] = {f: "" for f in TAG_FIELDS}
    if not text:
        return result
    for m in _TAG_RE.finditer(text):
        key = m.group(1).lower()
        value = m.group(2).strip()
        if value.lower() in _EMPTY_VALUES:
            continue
        if key == "info":
            parts = [p.strip() for p in value.split("|") if p.strip()]
            merged = [p for p in result["info"].split("|") if p] if result["info"] else []
            for p in parts:
                if p.lower() not in _EMPTY_VALUES and p not in merged:
                    merged.append(p)
            result["info"] = "|".join(merged)
        elif not result[key]:
            result[key] = value
    return result


def strip_customer_tags(text: str) -> str:
    """去掉完整文本里的状态标签与结束标记（用于落库和非流式场景）。"""
    if not text:
        return ""
    cleaned = _END_MARKER_RE.sub("", _TAG_RE.sub("", text))
    # 标签行剥离后可能留下空行，收一下尾部空白
    return cleaned.strip()


class TagStripper:
    """流式剥离器：按 token 喂入，吐出去掉标签后的可见文本。

    难点是标签会被切成多个 token（`[sta` + `te:interested]`），
    所以遇到 `[` 就先把尾巴缓冲住，等闭合后再判断是标签还是正文。
    """

    def __init__(self) -> None:
        self._buf = ""

    def feed(self, chunk: str) -> str:
        if chunk:
            self._buf += chunk
        return self._drain(final=False)

    def flush(self) -> str:
        return self._drain(final=True)

    def _drain(self, final: bool) -> str:
        out: list[str] = []
        while self._buf:
            idx = self._buf.find("[")
            if idx < 0:
                out.append(self._buf)
                self._buf = ""
                break
            if idx > 0:
                out.append(self._buf[:idx])
                self._buf = self._buf[idx:]

            # 这里 self._buf 一定以 [ 开头
            if self._buf.startswith("[["):
                m = _END_MARKER_RE.match(self._buf)
                if m:
                    self._buf = self._buf[m.end():]
                    continue
                # 可能是被切断的 [[END_TRAINING]]，先等
                if not final and len(self._buf) < len(END_TRAINING_MARKER):
                    break
                out.append(self._buf[0])
                self._buf = self._buf[1:]
                continue

            m = _TAG_RE.match(self._buf)
            if m:
                self._buf = self._buf[m.end():]
                continue

            close = self._buf.find("]")
            if close < 0:
                # 没有闭合：短尾巴可能是被切断的标签，长尾巴按正文处理
                if not final and len(self._buf) <= _MAX_TAG_LEN:
                    break
                out.append(self._buf[0])
                self._buf = self._buf[1:]
                continue
            out.append(self._buf[: close + 1])
            self._buf = self._buf[close + 1:]
        return "".join(out)


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, description="用户消息")
    session_id: str | None = Field(None, description="Session ID，为空则创建新对话")


def _sse_event(event: str, data: dict[str, Any]) -> str:
    """格式化一个 SSE 事件。"""
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _run_agent_stream(
    manager: AgentManager,
    session: Session,
    message: str,
    session_mgr: SessionManager,
):
    """
    同步生成器：驱动 AgentLoop.stream_run，逐事件 yield SSE 字符串。

    AgentLoop.stream_run 的回调（on_tool_call/on_tool_result）运行在
    worker 线程中，无法直接 yield，因此通过 queue 桥接：worker 线程
    把事件放入队列，主生成器逐个取出并 yield。

    StreamingResponse 会自动将同步生成器放入线程池迭代，不阻塞事件循环。
    """
    event_queue: "queue.Queue[tuple[str, dict[str, Any]] | None]" = queue.Queue()
    error_holder: list[Exception] = []
    # 顾客模拟场景：工具事件不推给前端（角色沉浸），但在服务端仍完整记录回答，
    # 用于兜底检测成交信号。
    is_customer = session.work_dir == "agent:customer"
    full_text_parts: list[str] = []

    def _on_tool_call(e: ToolCallEvent) -> None:
        if is_customer:
            return  # 顾客 Agent 的工具调用是内部行为，不暴露给学员
        args = e.arguments
        args_str = json.dumps(args, ensure_ascii=False)
        if len(args_str) > 1000:
            args = {"_truncated": args_str[:1000]}
        event_queue.put(("tool_call", {
            "name": e.name,
            "arguments": args,
            "call_id": e.call_id,
        }))

    def _on_tool_result(e: ToolResultEvent) -> None:
        if is_customer:
            return
        result = e.result
        truncated = False
        if len(result) > 1500:
            result = result[:1500]
            truncated = True
        event_queue.put(("tool_result", {
            "name": e.name,
            "call_id": e.call_id,
            "result": result,
            "truncated": truncated,
        }))

    # 顾客台词带 [state:xxx] 一类状态标签，必须实时剥离后才推给前端，
    # 否则学员会看到一堆方括号（标签常被切成多个 token，所以要缓冲处理）。
    stripper = TagStripper() if is_customer else None

    def _worker() -> None:
        try:
            loop = manager.get_or_create_loop(session)
            for token in loop.stream_run(
                message,
                on_tool_call=_on_tool_call,
                on_tool_result=_on_tool_result,
            ):
                full_text_parts.append(token)
                if stripper is None:
                    event_queue.put(("token", {"content": token}))
                    continue
                visible = stripper.feed(token)
                if visible:
                    event_queue.put(("token", {"content": visible}))
            if stripper is not None:
                tail = stripper.flush()
                if tail:
                    event_queue.put(("token", {"content": tail}))
            event_queue.put(None)  # 结束标记
        except Exception as exc:  # noqa: BLE001
            error_holder.append(exc)
            event_queue.put(None)

    worker = threading.Thread(target=_worker, daemon=True)
    worker.start()

    try:
        started_at = time.monotonic()
        while True:
            try:
                item = event_queue.get(timeout=KEEPALIVE_INTERVAL_SECONDS)
            except queue.Empty:
                # 长时间没有事件不代表出错：模型还在生成。发一条 SSE
                # 注释保活，别让前端的空闲看门狗替我们把慢回答判成失败。
                elapsed = time.monotonic() - started_at
                if elapsed > CHAT_MAX_SECONDS:
                    yield _sse_event(
                        "error",
                        {"message": f"单轮对话超过 {CHAT_MAX_SECONDS} 秒仍未完成，已中断"},
                    )
                    return
                yield ": keepalive\n\n"
                continue
            if item is None:
                break
            event_type, data = item
            yield _sse_event(event_type, data)

        if error_holder:
            raise error_holder[0]

        # 自动保存 session
        if manager.config.session.auto_save:
            session_mgr.save_session(session)

        # 状态标签解析：从顾客完整回复里提取 state/action/emotion/info/objection/signal
        customer_raw = "".join(full_text_parts)
        tags = parse_customer_tags(customer_raw) if is_customer else {}

        # 持久化本轮对话到 MySQL（顾客 Agent 才落库；教练评价由 training 路由落库）
        # 注意：落库失败不能阻断对话，但**必须留下痕迹**——
        # 历史上有过 except: pass 导致整场对话静默丢失、用户毫不知情的事故。
        db_warning = ""
        db_sid = 0
        turn_index = 0
        if is_customer and full_text_parts:
            # session.messages 末尾两条：user=销售顾问, assistant=客户
            # 这段刻意放在 try 外面：turn_index 还要用于"最大轮数自动收口"，
            # 落库失败不能把轮数算丢——算错会把正在进行的演练误判成超轮。
            sales_msg = ""
            recent = [m for m in session.messages if m.get("role") in ("user", "assistant")]
            if recent:
                if recent[-1].get("role") == "user":
                    sales_msg = recent[-1].get("content", "")
                elif len(recent) >= 2:
                    sales_msg = recent[-2].get("content", "")
            turn_index = len(recent) // 2
            try:
                with db.get_conn() as conn:
                    with conn.cursor() as cur:
                        cur.execute(
                            "SELECT session_id FROM sessions WHERE agent_session_id = %s ORDER BY session_id DESC LIMIT 1",
                            (session.id,),
                        )
                        row = cur.fetchone()
                        prev_state = ""
                        if row:
                            # 上一轮的 state_after 就是本轮的 state_before
                            cur.execute(
                                "SELECT state_after FROM turns WHERE session_id = %s "
                                "AND turn_index < %s ORDER BY turn_index DESC LIMIT 1",
                                (int(row[0]), turn_index),
                            )
                            p = cur.fetchone()
                            if p and p[0]:
                                prev_state = str(p[0])
                # 标签缺失就写 NULL，不再兜底成 'observing'。
                # 之前用 'observing' 填坑，导致 57/119 轮看起来都是"观察中"，
                # 无法区分"模型真的判断顾客在观察"和"模型没输出标签"——
                # 合规率只能靠人肉猜。
                #
                # 现在改为**按证据推导**（derive_customer_state），并把来源写进
                # turns.state_source：model / derived / carried / NULL。
                # 状态不再大面积缺失，而"模型自己说了多少"依然可统计。
                if not tags.get("state") or not tags.get("emotion"):
                    logger.warning(
                        "顾客状态标签缺失：agent_session_id=%s turn=%s raw=%s",
                        session.id, turn_index, (customer_raw or "")[:80],
                    )
                state_after, state_source = derive_customer_state(
                    customer_raw, tags, prev_state=prev_state, turn_index=turn_index
                )
                if row:
                    db_sid = int(row[0])
                    db.save_turn(
                        db_sid,
                        turn_index,
                        sales_msg,
                        strip_customer_tags(customer_raw),
                        state_before=prev_state or None,
                        state_after=state_after or None,
                        state_source=state_source or None,
                        emotion=tags.get("emotion", ""),
                        revealed_info=tags.get("info", ""),
                        objection=tags.get("objection", ""),
                        sales_signal=tags.get("signal", ""),
                    )
                else:
                    db_warning = "本轮对话未写入数据库：找不到对应的训练会话记录"
                    logger.warning(
                        "turn 落库跳过：agent_session_id=%s 在 sessions 表无对应记录（会话可能是改造前创建的）",
                        session.id,
                    )
            except Exception as exc:  # noqa: BLE001 - DB 失败不阻断对话
                db_warning = f"本轮对话未写入数据库：{exc}"
                logger.exception("turn 落库失败：agent_session_id=%s", session.id)

        # ------------------------------------------------------------------
        # 自动结束会话：由后端判定并**由后端写库**
        #
        # 以前这里只下发 purchase_detected，写 sessions.status 的只有
        # /api/training/evaluate。也就是说"自动结束"完全依赖前端那个
        # 1200ms 定时器去调 evaluate：页面一关、用户一走、网络一抖，
        # 会话就永远停在 active。实测库里 active 积了 9 场，最老 25 小时。
        #
        # 现在后端自己把会话收口（sessions.status/ended_at），
        # 前端只是"顺便把教练报告刷出来"，不再承担会话生命周期的责任。
        # ------------------------------------------------------------------
        auto_end_reason = ""
        purchase_detected = False
        if is_customer:
            action = tags.get("action", "").lower()
            if action in ("purchase", "leave"):
                purchase_detected = True
                auto_end_reason = action
            elif detect_purchase_commitment(customer_raw):
                purchase_detected = True
                auto_end_reason = "signal"
            elif turn_index >= AUTO_END_MAX_TURNS:
                # 顾客一直没决定：不能让它无限期占着 active。
                # 这场照样出教练报告——"没成交"本身就是有价值的训练结果。
                auto_end_reason = "max_turns"

        if auto_end_reason and db_sid:
            try:
                db.end_session(db_sid)
            except Exception as exc:  # noqa: BLE001 - 收尾失败不阻断对话
                db_warning = f"会话自动收尾失败：{exc}"
                logger.exception("自动结束会话写库失败：db_session_id=%s", db_sid)

        done_data: dict[str, Any] = {"session_id": session.id}
        if db_warning:
            done_data["db_warning"] = db_warning
        if purchase_detected:
            done_data["purchase_detected"] = True
        if auto_end_reason:
            done_data["auto_end"] = True
            done_data["end_reason"] = auto_end_reason
        # 带上本轮状态，前端可用于展示客户情绪变化
        if tags:
            done_data["customer_state"] = tags.get("state", "")
        yield _sse_event("done", done_data)

    except Exception as exc:  # noqa: BLE001
        yield _sse_event("error", {"message": str(exc)})
    finally:
        manager.release_session(session.id)


@router.post("/stream")
async def chat_stream(
    req: ChatRequest,
    manager: AgentManager = Depends(get_agent_manager),
    session_mgr: SessionManager = Depends(get_session_manager),
):
    """
    SSE 流式聊天接口。

    - 若 `session_id` 为空，自动创建新 Session。
    - 同一 session 同时只能有一个流式请求（防并发错乱）。
    - 返回 Server-Sent Events 流，包含 token / tool_call / tool_result / done / error。
    """
    # 解析 session
    if req.session_id:
        try:
            session = session_mgr.load_session(req.session_id)
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"Session 不存在：{req.session_id}")
        # 恢复 session 绑定的 agent 上下文（避免全局切换导致的上下文泄漏）
        # training/start 创建的 session work_dir 为 "agent:customer"
        if session.work_dir and session.work_dir.startswith("agent:"):
            agent_id = session.work_dir.split(":", 1)[1]
            if agent_id:
                manager.switch_agent(agent_id)
        # 场景正文随进程重启会丢（存在 config 内存映射里），这里按 session
        # 记住的 scenario_id 补登记。不补的话：服务重启后继续同一会话，
        # 顾客又变成"没有场景的通用顾客"，且没有任何报错。
        if session.scenario_id and session.scenario_id not in manager.config.scenario_prompts:
            scenario = get_scenario(session.scenario_id)
            if scenario is not None:
                # 场景正文里带 MySQL 客户画像的"剧本细则"，重启后补登记
                # 也要把画像一起带上，否则续聊时顾客会退回内置人设。
                profile = None
                try:
                    profile = db.get_customer_profile(scenario.id)
                except Exception:  # noqa: BLE001 - 画像取不到不该阻断对话
                    profile = None
                manager.register_scenario_prompt(
                    scenario.id, build_scenario_brief(scenario, profile)
                )
    else:
        session = session_mgr.new_session(work_dir=str(manager.config.resolved_work_dir()))

    # 并发保护：同一 session 不允许同时处理两个请求
    if not manager.try_acquire_session(session.id):
        raise HTTPException(
            status_code=409,
            detail="该会话正在处理其他请求，请等待当前回复完成后再发送。",
        )

    generator = _run_agent_stream(manager, session, req.message, session_mgr)

    return StreamingResponse(
        generator,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
