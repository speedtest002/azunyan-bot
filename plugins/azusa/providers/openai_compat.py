"""plugins/azusa/providers/openai_compat.py — Any backend with an OpenAI-style chat completions API"""
from __future__ import annotations

import base64
import json
import re
from contextlib import aclosing
from typing import Any

import openai

from plugins.azusa.config import AgentSettings, ModelConfig, ProviderConfig
from plugins.azusa.providers.base import (
    Deadline,
    DeadlineExceededError,
    Message,
    TextCallback,
    ToolCall,
    ToolSpec,
    Turn,
    timed_stream,
)

# Một số model trả phần suy nghĩ ngay trong content
_THINK_RE = re.compile(r"^\s*<think>.*?(?:</think>\s*|$)", re.DOTALL)

_clients: dict[tuple[str, str], openai.AsyncOpenAI] = {}


def _get_client(provider: ProviderConfig) -> openai.AsyncOpenAI:
    key = (provider.base_url or "", provider.api_key)
    if key not in _clients:
        # max_retries=0: agent tự chuyển sang model khác
        _clients[key] = openai.AsyncOpenAI(
            base_url=provider.base_url, api_key=provider.api_key or "none", max_retries=0
        )
    return _clients[key]


async def close_clients() -> None:
    clients = list(_clients.values())
    _clients.clear()
    for client in clients:
        await client.close()


def _message_param(message: Message) -> dict[str, Any]:
    if not message.images:
        return {"role": message.role, "content": message.text}
    return {
        "role": message.role,
        "content": [
            {"type": "text", "text": message.text},
            *(
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"},
                }
                for mime, data in message.images
            ),
        ],
    }


class _ToolCallBuffer:
    """Joins tool call fragments. Handles backends that reuse or omit the index."""

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []
        self._by_index: dict[int, dict[str, str]] = {}

    def add(self, delta: Any) -> None:
        index = delta.index if delta.index is not None else max(len(self.calls) - 1, 0)
        call = self._by_index.get(index)
        if call is None or (delta.id and call["id"] and delta.id != call["id"]):
            call = {"id": "", "name": "", "arguments": ""}
            self._by_index[index] = call
            self.calls.append(call)
        if delta.id:
            call["id"] = delta.id
        if delta.function:
            if delta.function.name:
                call["name"] = delta.function.name
            call["arguments"] += delta.function.arguments or ""


def _merge_reasoning(details: list[dict[str, Any]], fragments: list[dict[str, Any]]) -> None:
    """Join streamed OpenRouter reasoning_details that belong to the same block."""
    for item in fragments:
        last = details[-1] if details else None
        if (
            last is not None
            and item.get("index") is not None
            and (last.get("index"), last.get("type")) == (item.get("index"), item.get("type"))
        ):
            for key, value in item.items():
                if key in ("text", "summary", "data") and value:
                    last[key] = (last.get(key) or "") + value
                elif value is not None:
                    last[key] = value
        else:
            details.append(dict(item))


class OpenAISession:
    def __init__(
        self,
        model: ModelConfig,
        settings: AgentSettings,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> None:
        self._client = _get_client(model.provider)
        self._model = model
        self._settings = settings
        self._messages: list[dict[str, Any]] = [
            {"role": "system", "content": system},
            *(_message_param(m) for m in messages),
        ]
        self._tools = [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
            }
            for t in tools
        ]

    async def next_turn(self, *, allow_tools: bool, on_text: TextCallback, deadline: Deadline) -> Turn:
        kwargs: dict[str, Any] = {}
        if self._tools:
            kwargs["tools"] = self._tools
            kwargs["tool_choice"] = "auto" if allow_tools else "none"
        if self._model.extra_body:
            kwargs["extra_body"] = self._model.extra_body

        turn = Turn()
        raw_text = ""
        reasoning = ""
        reasoning_details: list[dict[str, Any]] = []
        buffer = _ToolCallBuffer()
        stream = timed_stream(
            self._client.chat.completions.create(
                model=self._model.model,
                messages=self._messages,
                stream=True,
                stream_options={"include_usage": True},
                **kwargs,
            ),
            self._settings,
            deadline,
        )
        try:
            async with aclosing(stream):
                async for chunk in stream:
                    if chunk.usage:
                        turn.tokens = chunk.usage.total_tokens or turn.tokens
                    if not chunk.choices:
                        continue
                    choice = chunk.choices[0]
                    if choice.finish_reason:
                        turn.reason = choice.finish_reason
                    delta = choice.delta
                    if delta is None:
                        continue
                    extra = delta.model_extra or {}
                    reasoning += extra.get("reasoning_content") or ""
                    _merge_reasoning(reasoning_details, extra.get("reasoning_details") or [])
                    for call in delta.tool_calls or []:
                        buffer.add(call)
                    if delta.content:
                        raw_text += delta.content
                        turn.text = _THINK_RE.sub("", raw_text)
                        if turn.text.strip():
                            await on_text(turn.text)
        except DeadlineExceededError:
            if not turn.text.strip():
                raise
            turn.finish = "deadline"
            return turn

        turn.finish = {"length": "length", "content_filter": "blocked"}.get(turn.reason, "stop")

        native_calls = []
        for i, call in enumerate(buffer.calls):
            call_id = call["id"] or f"call_{len(self._messages)}_{i}"
            try:
                args = json.loads(call["arguments"] or "{}")
            except ValueError:
                args = None
            if not isinstance(args, dict):
                args = None
            turn.tool_calls.append(ToolCall(call_id, call["name"], args))
            native_calls.append(
                {
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": call["name"],
                        "arguments": "{}" if args is None else call["arguments"] or "{}",
                    },
                }
            )

        native: dict[str, Any] = {"role": "assistant", "content": raw_text or None}
        if native_calls:
            native["tool_calls"] = native_calls
        # Model suy nghĩ cần nhận lại phần reasoning của lượt gọi tool
        if reasoning:
            native["reasoning_content"] = reasoning
        if reasoning_details:
            native["reasoning_details"] = reasoning_details
        self._messages.append(native)
        return turn

    def add_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        for call, result in results:
            self._messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
