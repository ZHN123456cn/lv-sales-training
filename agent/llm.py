"""
LLM 客户端封装。

使用 OpenAI SDK 连接 DeepSeek / OpenAI 兼容接口，支持：
- Function Calling（工具调用）
- 流式输出
- 非流式输出
"""

from __future__ import annotations

import json
from collections.abc import Generator
from typing import Any

from .config import LLMConfig
from .http_transport import build_http_client

try:
    from openai import OpenAI
except ImportError:
    OpenAI = None  # type: ignore[assignment]


class LLMClient:
    def __init__(self, config: LLMConfig) -> None:
        if OpenAI is None:
            raise RuntimeError("openai package is required to use LLMClient")
        self._config = config
        # 必须显式注入 transport：默认 client 会声明 br，而本机 brotli 1.0.9
        # 解不了 br，长输出/流式一律崩。详见 agent/http_transport.py。
        self._http_client = build_http_client(timeout=config.timeout)
        self._client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.timeout,
            max_retries=config.max_retries,
            http_client=self._http_client,
        )

    @property
    def transport_injected(self) -> bool:
        """是否成功注入了自定义 transport（False 时长输出可能因 br 解码失败而断）。"""
        return self._http_client is not None

    def close(self) -> None:
        """关闭底层 http client。

        LLMClient 现在可以被按需创建（教练评价用独立超时的那份），
        不关的话连接池会跟着对象一起滞留到 GC。
        """
        client = self._http_client
        self._http_client = None
        if client is None:
            return
        try:
            client.close()
        except Exception:  # noqa: BLE001 - 关闭失败不该影响主流程
            pass

    # ------------------------------------------------------------------
    # 公开接口
    # ------------------------------------------------------------------

    def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        stream: bool | None = None,
    ) -> "LLMResponse":
        """
        发起一次对话请求。

        Args:
            messages: OpenAI 格式消息列表
            tools:    工具 schema 列表（OpenAI function calling 格式）
            stream:   是否流式；None 则使用 config.streaming

        Returns:
            LLMResponse 对象，可判断是否含 tool_calls，也可迭代流式 token
        """
        use_stream = self._config.streaming if stream is None else stream
        api_messages = prepare_messages_for_provider(messages, self._config.provider)

        kwargs: dict[str, Any] = {
            "model": self._config.model,
            "messages": api_messages,
            "temperature": self._config.temperature,
            "stream": use_stream,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        want_usage = use_stream

        if want_usage:
            # 流式默认不回 usage；不显式要，成本口径永远是空的。
            # 但 `stream_options` 是 OpenAI 专有参数，部分兼容端点直接报
            # TypeError——那时必须回退，不能因为"想记成本"把主流程打挂。
            try:
                raw = self._client.chat.completions.create(
                    **kwargs, stream_options={"include_usage": True}
                )
            except TypeError:
                raw = self._client.chat.completions.create(**kwargs)
        else:
            raw = self._client.chat.completions.create(**kwargs)

        if use_stream:
            return _StreamingLLMResponse(raw)
        else:
            return _BlockingLLMResponse(raw)

    def chat_blocking(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> "LLMResponse":
        """强制非流式调用（loop 内部使用，工具调用阶段不适合流式）。"""
        return self.chat(messages, tools, stream=False)


# ---------------------------------------------------------------------------
# 响应抽象
# ---------------------------------------------------------------------------

class LLMResponse:
    """统一的 LLM 响应接口。"""

    @property
    def content(self) -> str:
        """最终文本内容（阻塞直到完整）。"""
        raise NotImplementedError

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        """
        返回工具调用列表，格式：
        [
          {
            "id": "call_xxx",
            "name": "tool_name",
            "arguments": {...}   # 已解析的 dict
          }
        ]
        空列表表示无工具调用。
        """
        raise NotImplementedError

    @property
    def has_tool_calls(self) -> bool:
        return len(self.tool_calls) > 0

    def stream_text(self) -> Generator[str, None, None]:
        """逐 token yield 文本（仅在无工具调用时有意义）。"""
        raise NotImplementedError

    def to_message(self) -> dict[str, Any]:
        """将响应转为 messages 格式的 assistant 消息 dict。"""
        raise NotImplementedError

    @property
    def usage(self) -> dict[str, int] | None:
        """本次调用的 token 用量；拿不到就返回 None（不要填 0 冒充"没花钱"）。"""
        return None


class _BlockingLLMResponse(LLMResponse):
    def __init__(self, completion: Any) -> None:
        self._msg = completion.choices[0].message
        self._usage = _extract_usage(getattr(completion, "usage", None))

    @property
    def usage(self) -> dict[str, int] | None:
        return self._usage

    @property
    def content(self) -> str:
        return self._msg.content or ""

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        if not self._msg.tool_calls:
            return []
        result = []
        for tc in self._msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                args = {}
            result.append({
                "id": tc.id,
                "name": tc.function.name,
                "arguments": args,
            })
        return result

    def stream_text(self) -> Generator[str, None, None]:
        yield self.content

    def to_message(self) -> dict[str, Any]:
        msg: dict[str, Any] = {"role": "assistant"}
        if self._msg.content:
            msg["content"] = self._msg.content
        reasoning_content = _get_provider_extra(self._msg, "reasoning_content")
        if reasoning_content:
            msg["reasoning_content"] = reasoning_content
        if self._msg.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in self._msg.tool_calls
            ]
        return msg


class _StreamingLLMResponse(LLMResponse):
    """
    流式响应：**惰性**消费上游流。
    工具调用阶段会自动降级为阻塞（因为流式 tool_calls 需要拼接）。

    为什么改成惰性：
        原来是 __init__ 里 `list(stream)` 一次性把整个流读干净，
        再交给调用方。那样虽然协议上是流式，**实际行为**和阻塞调用一样：
          - token 全部缓冲完才吐给调用方 → 前端拿到的是整段话；
          - 更糟的是，整段读完后才 parse，导致 `usage` / `has_tool_calls`
            这些属性必须在读完之后才拿得到。
        惰性消费后：
          - stream_text() 逐 chunk 实时吐出，调用方（前端）能真流式；
          - 上游每个 chunk 是一次独立的网络读，httpx 的 read timeout
            变成"两个 chunk 之间的空闲超时"，而不是"整段响应的总时长"。
            provider 生成慢但持续吐 token 时不会被砍断——这是消除
            "重试 4 次、耗时 229s"的根本原因。
        惰性不影响语义：content / tool_calls / to_message / usage
        仍返回完整内容，只是需要时才把剩余流读完。
    """

    def __init__(self, stream: Any) -> None:
        self._raw_stream = stream
        self._chunks: list[Any] = []
        self._consumed = False
        self._parsed = False
        self._content = ""
        self._reasoning_content = ""
        self._raw_tool_calls: list[dict[str, Any]] = []
        # 流式的 usage 只出现在最后一个 chunk（且需要 stream_options.include_usage）
        self._usage: dict[str, int] | None = None

    def _consume_all(self) -> None:
        """把剩余的上游流读完（幂等）。"""
        if self._consumed:
            return
        # 先标记再读：防止读的过程中异常，导致下次进来又从头读一遍
        # 已消费的上游流（上游流不可重放）。
        self._consumed = True
        try:
            for chunk in self._raw_stream:
                self._chunks.append(chunk)
        finally:
            # 中途异常也要把已收到的 chunk 解析出来，否则 content 变成空串，
            # 上层会误以为"模型什么都没说"。
            self._parse()

    def _parse(self) -> None:
        """从已收集的 chunk 解析内容（幂等）。"""
        if self._parsed:
            return
        self._parsed = True
        self._content, self._reasoning_content, self._raw_tool_calls = self._parse_chunks()
        for chunk in reversed(self._chunks):
            found = _extract_usage(getattr(chunk, "usage", None))
            if found is not None:
                self._usage = found
                break

    @property
    def usage(self) -> dict[str, int] | None:
        self._consume_all()
        return self._usage

    def _parse_chunks(self) -> tuple[str, str, list[dict[str, Any]]]:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        # tool_calls 是按 index 拆开流式发送的，需要合并
        tc_map: dict[int, dict[str, Any]] = {}

        for chunk in self._chunks:
            delta = chunk.choices[0].delta if chunk.choices else None
            if delta is None:
                continue
            if delta.content:
                content_parts.append(delta.content)
            reasoning_content = _get_provider_extra(delta, "reasoning_content")
            if reasoning_content:
                reasoning_parts.append(reasoning_content)
            if delta.tool_calls:
                for tc_delta in delta.tool_calls:
                    idx = tc_delta.index
                    if idx not in tc_map:
                        tc_map[idx] = {
                            "id": "",
                            "type": "function",
                            "function": {"name": "", "arguments": ""},
                        }
                    if tc_delta.id:
                        tc_map[idx]["id"] = tc_delta.id
                    if tc_delta.function:
                        if tc_delta.function.name:
                            tc_map[idx]["function"]["name"] += tc_delta.function.name
                        if tc_delta.function.arguments:
                            tc_map[idx]["function"]["arguments"] += tc_delta.function.arguments

        raw_tool_calls = [tc_map[i] for i in sorted(tc_map)]
        return "".join(content_parts), "".join(reasoning_parts), raw_tool_calls

    @property
    def content(self) -> str:
        self._consume_all()
        return self._content

    @property
    def tool_calls(self) -> list[dict[str, Any]]:
        self._consume_all()
        result = []
        for tc in self._raw_tool_calls:
            try:
                args = json.loads(tc["function"]["arguments"])
            except json.JSONDecodeError:
                args = {}
            result.append({
                "id": tc["id"],
                "name": tc["function"]["name"],
                "arguments": args,
            })
        return result

    def stream_text(self) -> Generator[str, None, None]:
        """逐 chunk 实时 yield 上游内容。"""
        if self._consumed:
            # 已经读完了，重放缓冲的内容
            for chunk in self._chunks:
                delta = chunk.choices[0].delta if chunk.choices else None
                if delta and delta.content:
                    yield delta.content
            return
        for chunk in self._raw_stream:
            self._chunks.append(chunk)
            delta = chunk.choices[0].delta if chunk.choices else None
            if delta and delta.content:
                yield delta.content
        self._consumed = True
        self._parse()

    def to_message(self) -> dict[str, Any]:
        self._consume_all()
        msg: dict[str, Any] = {"role": "assistant"}
        if self._content:
            msg["content"] = self._content
        if self._reasoning_content:
            msg["reasoning_content"] = self._reasoning_content
        if self._raw_tool_calls:
            msg["tool_calls"] = self._raw_tool_calls
        return msg


def prepare_messages_for_provider(
    messages: list[dict[str, Any]],
    provider: str,
) -> list[dict[str, Any]]:
    """Return provider-compatible messages without mutating session history."""
    if _is_deepseek_provider(provider):
        return _prepare_deepseek_messages(messages)
    return [_strip_provider_reasoning_fields(m) for m in messages]


def _is_deepseek_provider(provider: str) -> bool:
    return provider.strip().lower() == "deepseek"


def _prepare_deepseek_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    has_reasoning_history = any(
        m.get("role") == "assistant" and bool(m.get("reasoning_content"))
        for m in messages
    )
    prepared: list[dict[str, Any]] = []
    valid_tool_call_ids: set[str] = set()

    for message in messages:
        msg = _prepare_deepseek_message(message)
        if msg.get("role") == "assistant" and has_reasoning_history and not msg.get("reasoning_content"):
            # Legacy sessions may contain assistant messages created before we
            # preserved DeepSeek reasoning_content. They cannot be repaired, and
            # DeepSeek rejects them in thinking mode, so omit them at API time.
            continue
        for tool_call in msg.get("tool_calls") or []:
            call_id = tool_call.get("id")
            if isinstance(call_id, str) and call_id:
                valid_tool_call_ids.add(call_id)
        prepared.append(msg)

    if not valid_tool_call_ids:
        return [m for m in prepared if m.get("role") != "tool"]

    return [
        m for m in prepared
        if m.get("role") != "tool" or m.get("tool_call_id") in valid_tool_call_ids
    ]


def _prepare_deepseek_message(message: dict[str, Any]) -> dict[str, Any]:
    msg = dict(message)
    if msg.get("role") != "assistant":
        msg.pop("reasoning_content", None)
        return msg
    if not msg.get("reasoning_content"):
        msg.pop("reasoning_content", None)
    return msg


def _strip_provider_reasoning_fields(message: dict[str, Any]) -> dict[str, Any]:
    msg = dict(message)
    msg.pop("reasoning_content", None)
    return msg


def _extract_usage(usage: Any) -> dict[str, int] | None:
    """把 provider 的 usage 归一成 {prompt, completion}；拿不到返回 None。

    返回 None 而不是 0：0 会被读成"这次调用没花 token"，而 None 才是"没采到"。
    成本口径里这两件事必须分开，否则报告会给出一个看起来很精确的假数字。
    """
    if usage is None:
        return None
    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    if prompt is None and completion is None:
        return None
    return {"prompt": int(prompt or 0), "completion": int(completion or 0)}


def _get_provider_extra(obj: Any, field: str) -> Any:
    value = getattr(obj, field, None)
    if value is not None:
        return value
    model_extra = getattr(obj, "model_extra", None)
    if isinstance(model_extra, dict):
        return model_extra.get(field)
    if isinstance(obj, dict):
        return obj.get(field)
    return None
