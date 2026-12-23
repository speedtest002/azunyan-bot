"""plugins/azusa/tools/registry.py — Tool definitions, argument validation and the safety gate"""
from __future__ import annotations

import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import hikari

from core.prompts import Prompts
from plugins.azusa.config import AgentConfig
from plugins.azusa.providers.base import Deadline, ToolCall, ToolSpec

log = logging.getLogger("azunyan.azusa")

MAX_RESULT_LEN = 6000

# Nguồn nội dung không do người ra lệnh viết
SOURCE_REPLY = "reply"


class ToolError(Exception):
    """A failure whose message is given to the model and may be shown to the user."""


@dataclass(slots=True)
class ActionPlan:
    """A fully checked action, ready to run. Built again after confirmation."""

    summary: str
    execute: Callable[[], Awaitable[str | None]]
    target_id: int | None = None
    force_confirm: bool = False


@dataclass(slots=True)
class ToolContext:
    app: hikari.GatewayBot
    config: AgentConfig
    prompts: Prompts
    http: aiohttp.ClientSession
    message: hikari.Message
    invoker: hikari.User
    guild: hikari.GatewayGuild | None
    confirm: Callable[[str], Awaitable[str]]  # -> "yes" | "no" | "timeout"
    deadline: Deadline
    note_service: Any = None
    # Tác giả của tin nhắn đang được reply (metadata từ Discord, không phải nội dung)
    replied_author_id: int | None = None
    untrusted: set[str] = field(default_factory=set)
    sources: list[tuple[str | None, str | None]] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    journal: list[str] = field(default_factory=list)
    attempted: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    description: str
    properties: dict[str, dict[str, Any]]
    required: tuple[str, ...] = ()
    # Đúng một trong hai: run (chỉ đọc) hoặc prepare (hành động, trả về ActionPlan)
    run: Callable[[ToolContext, dict[str, Any]], Awaitable[str]] | None = None
    prepare: Callable[[ToolContext, dict[str, Any]], Awaitable[ActionPlan]] | None = None
    dangerous: bool = False
    guild_only: bool = False
    untrusted_output: bool = True

    @property
    def spec(self) -> ToolSpec:
        return ToolSpec(
            self.name,
            self.description,
            {
                "type": "object",
                "properties": self.properties,
                "required": list(self.required),
            },
        )


def validate_args(tool: Tool, args: dict[str, Any] | None) -> dict[str, Any]:
    if args is None:
        raise ToolError("Tham số không phải JSON hợp lệ.")
    clean: dict[str, Any] = {}
    for name, value in args.items():
        schema = tool.properties.get(name)
        if schema is None:
            raise ToolError(f"Tham số không tồn tại: {name}")
        if value is None:
            continue
        if schema["type"] == "integer":
            try:
                number = int(value)
                if isinstance(value, bool) or float(value) != number:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise ToolError(f"{name} phải là số nguyên.") from None
            low, high = schema.get("minimum", number), schema.get("maximum", number)
            if not low <= number <= high:
                raise ToolError(f"{name} phải trong khoảng {low} đến {high}.")
            clean[name] = number
        else:
            if isinstance(value, (dict, list, bool)):
                raise ToolError(f"{name} phải là chuỗi.")
            text = str(value).strip()
            if "enum" in schema and text not in schema["enum"]:
                raise ToolError(f"{name} phải là một trong: {', '.join(schema['enum'])}")
            if len(text) > schema.get("maxLength", 1000):
                raise ToolError(f"{name} quá dài.")
            if text:
                clean[name] = text
    for name in tool.required:
        if name not in clean:
            raise ToolError(f"Thiếu tham số: {name}")
    return clean


def needs_confirmation(tool: Tool, plan: ActionPlan, ctx: ToolContext) -> bool:
    if tool.dangerous or plan.force_confirm:
        return True
    if not ctx.untrusted:
        return False
    # "mute thằng này": người bị mute đúng là người viết tin đang được reply
    return not (
        tool.name == "timeout_member"
        and ctx.untrusted == {SOURCE_REPLY}
        and plan.target_id is not None
        and plan.target_id == ctx.replied_author_id
    )


class Registry:
    def __init__(self, tools: list[Tool]) -> None:
        self._tools = {tool.name: tool for tool in tools}

    def available(self, ctx: ToolContext) -> list[Tool]:
        return [
            tool
            for tool in self._tools.values()
            if tool.name not in ctx.config.disabled_tools and (ctx.guild is not None or not tool.guild_only)
        ]

    async def call(self, ctx: ToolContext, call: ToolCall) -> str:
        """Run one tool call. Always returns text for the model, never raises for tool failures."""
        tool = next((t for t in self.available(ctx) if t.name == call.name), None)
        if tool is None:
            return f"Lỗi: tool {call.name!r} không tồn tại hoặc không dùng được ở đây."
        try:
            args = validate_args(tool, call.args)
            if tool.prepare is not None:
                result = await self._run_action(ctx, tool, args)
            else:
                result = await tool.run(ctx, args)  # type: ignore[misc]
                if tool.untrusted_output:
                    ctx.untrusted.add(tool.name)
        except ToolError as exc:
            result = f"Lỗi: {exc}"
        except hikari.ForbiddenError:
            result = "Lỗi: Discord từ chối vì bot không đủ quyền."
        except Exception as exc:
            log.exception("Tool %s failed", tool.name)
            result = f"Lỗi: tool gặp sự cố ({type(exc).__name__})."
        if len(result) > MAX_RESULT_LEN:
            result = result[:MAX_RESULT_LEN] + "\n[đã cắt bớt]"
        ctx.journal.append(f"{tool.name}({json.dumps(call.args, ensure_ascii=False)}) -> {result}")
        return result

    async def _run_action(self, ctx: ToolContext, tool: Tool, args: dict[str, Any]) -> str:
        key = f"{tool.name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
        if key in ctx.attempted:
            return f"Hành động này đã được xử lý trước đó, không chạy lại. Kết quả: {ctx.attempted[key]}"

        plan = await tool.prepare(ctx, args)  # type: ignore[misc]
        if len(ctx.attempted) >= ctx.config.settings.max_actions:
            raise ToolError("Đã đạt giới hạn số hành động cho một yêu cầu.")

        # Ghi trước khi chạy: nếu lỗi giữa chừng thì cũng không tự làm lại
        ctx.attempted[key] = "không rõ kết quả"
        try:
            result = await self._confirm_and_execute(ctx, tool, args, plan)
        except Exception as exc:
            reason = "bot không đủ quyền" if isinstance(exc, hikari.ForbiddenError) else str(exc)
            if not isinstance(exc, (ToolError, hikari.ForbiddenError)):
                reason = "Discord báo lỗi hoặc không phản hồi, hãy kiểm tra lại"
            ctx.actions.append(f"❌ {plan.summary} — {reason}")
            ctx.attempted[key] = f"thất bại: {reason}"
            raise
        ctx.attempted[key] = result
        return result

    async def _confirm_and_execute(
        self, ctx: ToolContext, tool: Tool, args: dict[str, Any], plan: ActionPlan
    ) -> str:
        if needs_confirmation(tool, plan, ctx):
            started = time.monotonic()
            answer = await ctx.confirm(plan.summary)
            ctx.deadline.extend(time.monotonic() - started)
            if answer != "yes":
                reason = "đã huỷ" if answer == "no" else "hết thời gian xác nhận"
                ctx.actions.append(f"🚫 {plan.summary} — {reason}")
                return f"KHÔNG thực hiện: {reason}. Không thử lại."
            # Quyền hoặc role có thể đã đổi trong lúc chờ
            fresh = await tool.prepare(ctx, args)  # type: ignore[misc]
            if fresh.summary != plan.summary:
                raise ToolError("Thông tin đã thay đổi trong lúc chờ xác nhận.")
            plan = fresh

        detail = await plan.execute()
        summary = f"{plan.summary} ({detail})" if detail else plan.summary
        ctx.actions.append(f"✅ {summary}")
        log.info(
            "Action by %s (%s) in guild %s: %s %s",
            ctx.invoker.username, ctx.invoker.id, ctx.guild.id if ctx.guild else None, tool.name, args,
        )
        return f"Đã thực hiện: {summary}"
