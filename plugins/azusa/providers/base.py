"""plugins/azusa/providers/base.py — Provider-neutral types shared by all backends"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from plugins.ai.core import AIUserError
from plugins.azusa.config import AgentSettings

TextCallback = Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class Message:
    role: str  # "user" | "assistant"
    text: str
    images: list[tuple[str, bytes]] = field(default_factory=list)  # (mime, data)
    author_id: int = 0


@dataclass(slots=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]


@dataclass(slots=True)
class ToolCall:
    id: str
    name: str
    args: dict[str, Any] | None  # None: model sent invalid JSON


@dataclass(slots=True)
class Turn:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    tokens: int = 0
    finish: str = "stop"  # "stop" | "length" | "blocked" | "deadline"
    reason: str = ""


class EmptyResponseError(RuntimeError):
    """The model finished without text or tool calls."""


class DeadlineExceededError(AIUserError):
    def __init__(self) -> None:
        super().__init__("Xử lý quá lâu nên đã dừng — vui lòng thử lại sau.")


class ContentBlockedError(AIUserError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"Nội dung bị bộ lọc của model chặn ({reason}) — hãy thử diễn đạt khác.")
        self.reason = reason


class Deadline:
    """Total time budget. Time spent waiting for the user is given back with extend()."""

    def __init__(self, seconds: float) -> None:
        self._at = time.monotonic() + seconds

    @property
    def remaining(self) -> float:
        return self._at - time.monotonic()

    @property
    def expired(self) -> bool:
        return self.remaining <= 0

    def extend(self, seconds: float) -> None:
        self._at += seconds


class Session(Protocol):
    """One model's conversation. Keeps the provider's native history between turns."""

    async def next_turn(self, *, allow_tools: bool, on_text: TextCallback, deadline: Deadline) -> Turn: ...

    def add_tool_results(self, results: list[tuple[ToolCall, str]]) -> None: ...


async def timed_stream(
    opener: Awaitable[Any],
    settings: AgentSettings,
    deadline: Deadline,
) -> AsyncIterator[Any]:
    """Open a stream and yield its chunks, enforcing per-step timeouts and the total deadline."""

    async def wait(awaitable: Awaitable[Any], timeout: float) -> Any:
        try:
            return await asyncio.wait_for(awaitable, min(timeout, deadline.remaining))
        except TimeoutError:
            if deadline.expired:
                raise DeadlineExceededError from None
            raise

    stream = await wait(opener, settings.request_timeout_seconds)
    try:
        iterator = aiter(stream)
        while True:
            try:
                chunk = await wait(anext(iterator), settings.stream_chunk_timeout_seconds)
            except StopAsyncIteration:
                return
            yield chunk
    finally:
        close = getattr(stream, "aclose", None) or getattr(stream, "close", None)
        if close is not None:
            try:
                await close()
            except Exception:
                pass
