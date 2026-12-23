"""plugins/azusa/agent.py — The model -> tools -> model loop with model fallback"""
from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

import aiohttp
import openai
from google.genai import errors as genai_errors

from plugins.ai.core import AIUserError
from plugins.ai.views import find_open_code_fence
from plugins.azusa.config import AgentSettings, ModelConfig
from plugins.azusa.providers import create_session
from plugins.azusa.providers.base import (
    ContentBlockedError,
    DeadlineExceededError,
    EmptyResponseError,
    Message,
    Turn,
)
from plugins.azusa.tools.registry import Registry, ToolContext

log = logging.getLogger("azunyan.azusa")

_NOTICES = {
    "length": "Câu trả lời bị cắt do đạt giới hạn độ dài.",
    "blocked": "Câu trả lời bị bộ lọc của model cắt.",
    "deadline": "Câu trả lời bị cắt do quá thời gian xử lý.",
}


@dataclass(slots=True)
class AgentUI:
    """Progress callbacks. They must not raise."""

    text: Callable[[str, str], Awaitable[None]]  # (model name, text so far)
    status: Callable[[str], Awaitable[None]]


@dataclass(slots=True)
class AgentResult:
    text: str
    model_name: str
    tokens: int


class Cooldowns:
    def __init__(self) -> None:
        self._items: dict[str, tuple[float, int]] = {}

    def order(self, models: list[ModelConfig]) -> list[ModelConfig]:
        """Healthy models first in config order, then cooling ones by earliest expiry."""
        now = time.monotonic()
        until = {m.key: self._items.get(m.key, (0.0, 0))[0] for m in models}
        return sorted(models, key=lambda m: until[m.key] if until[m.key] > now else 0.0)

    def fail(self, key: str, settings: AgentSettings, *, permanent: bool) -> None:
        failures = self._items.get(key, (0.0, 0))[1] + 1
        longest = max(settings.max_cooldown_seconds, settings.cooldown_seconds)
        seconds = longest if permanent else min(settings.cooldown_seconds * 2 ** min(failures - 1, 16), longest)
        self._items[key] = (time.monotonic() + seconds, failures)

    def success(self, key: str) -> None:
        self._items.pop(key, None)

    def clear(self) -> None:
        self._items.clear()


COOLDOWNS = Cooldowns()


def classify_error(exc: Exception) -> str | None:
    """Return "temporary", "permanent", or None when the model itself is not at fault."""
    if isinstance(exc, (TimeoutError, ConnectionError, aiohttp.ClientError, EmptyResponseError)):
        return "temporary"
    if isinstance(exc, openai.APIStatusError):
        code: int | None = exc.status_code
    elif isinstance(exc, genai_errors.APIError):
        code = exc.code
    else:
        # APIError không có status: lỗi kết nối, hoặc lỗi nằm trong stream
        return "temporary" if isinstance(exc, openai.APIError) else None
    if code in (401, 402, 403, 404):
        return "permanent"
    return "temporary" if code in (408, 409, 429) or (code or 0) >= 500 else None


def _with_handoff(messages: list[Message], ctx: ToolContext) -> list[Message]:
    """Tell a replacement model what already ran, so it does not repeat it."""
    if not ctx.journal:
        return messages
    note = "\n".join(f"- {line}" for line in ctx.journal)
    last = messages[-1]
    text = f"{last.text}\n\n{ctx.prompts.render('agent_handoff', journal=note)}"
    return [*messages[:-1], replace(last, text=text)]


def _append_notice(text: str, notice: str) -> str:
    if find_open_code_fence(text) is not None:
        text += "\n```"
    return f"{text}\n\n-# ⚠️ {notice}"


async def run_agent(
    *,
    messages: list[Message],
    build_system: Callable[[bool], str],
    registry: Registry,
    ctx: ToolContext,
    ui: AgentUI,
) -> AgentResult:
    models = list(ctx.config.models)
    if any(m.images for m in messages):
        with_vision = [m for m in models if m.supports_images]
        if with_vision:
            models = with_vision
        else:  # Vẫn làm được yêu cầu không cần xem ảnh, vd: "mute thằng này"
            note = ctx.prompts.render("agent_images_unsupported")
            messages = [
                replace(m, images=[], text=f"{m.text}\n{note}")
                if m.images else m
                for m in messages
            ]
    if not models:
        raise AIUserError("Agent chưa được cấu hình model nào.")

    last_error: Exception | None = None
    for attempt, model in enumerate(COOLDOWNS.order(models)):
        if ctx.deadline.expired:
            raise DeadlineExceededError from last_error
        if attempt:
            await ui.status("✦ Model gặp sự cố, đang thử model khác...")
        try:
            result = await _run_model(model, messages, build_system, registry, ctx, ui)
            COOLDOWNS.success(model.key)
            return result
        except DeadlineExceededError:
            raise
        except Exception as exc:
            last_error = exc
            kind = classify_error(exc)
            if kind:
                COOLDOWNS.fail(model.key, ctx.config.settings, permanent=kind == "permanent")
            log.warning(
                "Model %s failed (%s): %s: %s", model.key, kind or "no cooldown", type(exc).__name__, str(exc)[:500]
            )

    if isinstance(last_error, ContentBlockedError):
        raise last_error
    raise AIUserError("Không model nào trả lời được — vui lòng thử lại sau ít phút.") from last_error


async def _run_model(
    model: ModelConfig,
    messages: list[Message],
    build_system: Callable[[bool], str],
    registry: Registry,
    ctx: ToolContext,
    ui: AgentUI,
) -> AgentResult:
    settings = ctx.config.settings
    tools = [tool.spec for tool in registry.available(ctx)] if model.supports_tools else []
    session = create_session(
        model, settings, build_system(bool(tools)), _with_handoff(messages, ctx), tools
    )
    tokens = 0
    turn = Turn()

    async def on_text(text: str) -> None:
        await ui.text(model.name, text)

    for step in range(settings.max_steps + 1):
        allow_tools = bool(tools) and step < settings.max_steps
        turn = await session.next_turn(allow_tools=allow_tools, on_text=on_text, deadline=ctx.deadline)
        tokens += turn.tokens
        if not turn.tool_calls or not allow_tools:
            break
        results = []
        for call in turn.tool_calls:
            if ctx.deadline.expired:
                raise DeadlineExceededError
            await ui.status(f"✦ Đang dùng `{call.name[:60]}`...")
            results.append((call, await registry.call(ctx, call)))
        session.add_tool_results(results)

    text = turn.text.strip()
    if not text:
        if turn.finish == "blocked":
            raise ContentBlockedError(turn.reason)
        if not ctx.actions:
            raise EmptyResponseError(f"finish_reason={turn.reason or None}")
        text = "Đã xử lý xong, kết quả ở bên dưới."
    if turn.finish in _NOTICES:
        text = _append_notice(text, _NOTICES[turn.finish])
    return AgentResult(text, model.name, tokens)
