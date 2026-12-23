"""plugins/azusa/tools/moderation.py — Actions on members and messages.

Every prepare function checks permissions and hierarchy itself; nothing relies on the model.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import hikari

from core.permissions import guild_permissions, is_above_member, is_above_role
from plugins.azusa.tools.registry import ActionPlan, Tool, ToolContext, ToolError
from plugins.azusa.tools.server import (
    fetch_member,
    one_line,
    parse_id,
    require_channel_permission,
    require_guild,
)

P = hikari.Permissions

_PRIVILEGED = (
    P.ADMINISTRATOR | P.MANAGE_GUILD | P.MANAGE_ROLES | P.MANAGE_CHANNELS | P.MANAGE_WEBHOOKS
    | P.MANAGE_MESSAGES | P.MANAGE_THREADS | P.MANAGE_NICKNAMES | P.MODERATE_MEMBERS
    | P.KICK_MEMBERS | P.BAN_MEMBERS | P.MENTION_ROLES
)
_BULK_DELETE_MAX_AGE = timedelta(days=14)
_DELETE_SCAN_LIMIT = 500

_USER = {"type": "string", "description": "ID của thành viên"}
_REASON = {"type": "string", "maxLength": 300, "description": "Lý do, nếu người dùng có nêu"}


def _audit_reason(ctx: ToolContext, args: dict[str, Any]) -> str:
    who = f"{ctx.invoker.username} ({ctx.invoker.id})"
    return one_line_reason(f"[AI, theo lệnh của {who}] {args.get('reason', '')}")


def one_line_reason(text: str) -> str:
    return " ".join(text.split())[:450]


def _label(user: hikari.User) -> str:
    name = user.display_name if isinstance(user, hikari.Member) else user.username
    return f"{user.mention} ({one_line(name)})"


def _with_reason(summary: str, args: dict[str, Any]) -> str:
    return f"{summary}, lý do: {one_line_reason(args['reason'])[:200]}" if "reason" in args else summary


async def _actors(
    ctx: ToolContext, permission: hikari.Permissions, label: str
) -> tuple[hikari.GatewayGuild, hikari.Member, hikari.Member]:
    """Return (guild, invoker, bot) once both hold the permission. The invoker is fetched fresh."""
    guild = require_guild(ctx)
    invoker = await fetch_member(ctx, ctx.invoker.id)
    if not guild_permissions(guild, invoker) & permission:
        raise ToolError(f"Người ra lệnh không có quyền {label}.")
    bot = guild.get_my_member()
    if bot is None or not guild_permissions(guild, bot) & permission:
        raise ToolError(f"Bot không có quyền {label}.")
    return guild, invoker, bot


async def _member_target(
    ctx: ToolContext, args: dict[str, Any], permission: hikari.Permissions, label: str
) -> tuple[hikari.GatewayGuild, hikari.Member, hikari.Member, hikari.Member]:
    guild, invoker, bot = await _actors(ctx, permission, label)
    target = await fetch_member(ctx, parse_id(args["user_id"]))
    _check_hierarchy(guild, invoker, bot, target)
    return guild, invoker, bot, target


def _check_hierarchy(
    guild: hikari.GatewayGuild, invoker: hikari.Member, bot: hikari.Member, target: hikari.Member
) -> None:
    if target.id == invoker.id:
        raise ToolError("Không thể tự thực hiện lên chính mình.")
    if target.id == bot.id:
        raise ToolError("Không thể thực hiện lên chính bot.")
    if target.id == guild.owner_id:
        raise ToolError("Không thể thực hiện lên chủ server.")
    if not is_above_member(guild, invoker, target):
        raise ToolError("Role của người ra lệnh không cao hơn người này.")
    if not is_above_member(guild, bot, target):
        raise ToolError("Role của bot không cao hơn người này.")


def _duration(minutes: int) -> str:
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    parts = [f"{n} {unit}" for n, unit in ((days, "ngày"), (hours, "giờ"), (mins, "phút")) if n]
    return " ".join(parts)


async def _timeout(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    guild, _, _, target = await _member_target(ctx, args, P.MODERATE_MEMBERS, "timeout thành viên")
    if guild_permissions(guild, target) & P.ADMINISTRATOR:
        raise ToolError("Discord không cho timeout người có quyền quản trị viên.")

    async def execute() -> None:
        until = datetime.now(timezone.utc) + timedelta(minutes=args["minutes"])
        await ctx.app.rest.edit_member(
            guild.id, target.id, communication_disabled_until=until, reason=_audit_reason(ctx, args)
        )

    return ActionPlan(
        _with_reason(f"Mute {_label(target)} trong {_duration(args['minutes'])}", args), execute, target.id
    )


async def _remove_timeout(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    guild, _, _, target = await _member_target(ctx, args, P.MODERATE_MEMBERS, "timeout thành viên")

    async def execute() -> None:
        await ctx.app.rest.edit_member(
            guild.id, target.id, communication_disabled_until=None, reason=_audit_reason(ctx, args)
        )

    return ActionPlan(f"Gỡ mute cho {_label(target)}", execute, target.id)


def _resolve_role(guild: hikari.GatewayGuild, value: str) -> hikari.Role:
    roles = guild.get_roles()
    digits = value.strip("<@&> ")
    if digits.isascii() and digits.isdigit() and (role := roles.get(hikari.Snowflake(digits))):
        return role
    matches = [r for r in roles.values() if r.name.casefold() == value.lstrip("@").casefold()]
    if not matches:
        raise ToolError(f"Không có role {value!r}. Dùng list_roles để xem danh sách.")
    if len(matches) > 1:
        raise ToolError("Có nhiều role trùng tên, hãy dùng ID.")
    return matches[0]


async def _change_role(ctx: ToolContext, args: dict[str, Any], *, add: bool) -> ActionPlan:
    guild, invoker, bot, target = await _member_target(ctx, args, P.MANAGE_ROLES, "quản lý role")
    role = _resolve_role(guild, args["role"])
    if role.id == guild.id or role.is_managed:
        raise ToolError("Không thể gán hay gỡ role này.")
    if not is_above_role(guild, invoker, role):
        raise ToolError("Role này không thấp hơn role cao nhất của người ra lệnh.")
    if not is_above_role(guild, bot, role):
        raise ToolError("Role này không thấp hơn role cao nhất của bot.")
    if (role.id in target.role_ids) == add:
        raise ToolError("Người này đã có role đó." if add else "Người này không có role đó.")

    async def execute() -> None:
        method = ctx.app.rest.add_role_to_member if add else ctx.app.rest.remove_role_from_member
        await method(guild.id, target.id, role.id, reason=_audit_reason(ctx, args))

    verb = "Thêm role {} cho" if add else "Gỡ role {} khỏi"
    return ActionPlan(
        f"{verb.format(f'**{one_line(role.name)}**')} {_label(target)}",
        execute,
        target.id,
        force_confirm=bool(role.permissions & _PRIVILEGED),
    )


async def _add_role(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    return await _change_role(ctx, args, add=True)


async def _remove_role(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    return await _change_role(ctx, args, add=False)


async def _kick(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    guild, _, _, target = await _member_target(ctx, args, P.KICK_MEMBERS, "kick thành viên")

    async def execute() -> None:
        await ctx.app.rest.kick_user(guild.id, target.id, reason=_audit_reason(ctx, args))

    return ActionPlan(_with_reason(f"Kick {_label(target)}", args), execute, target.id)


async def _ban(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    guild, invoker, bot = await _actors(ctx, P.BAN_MEMBERS, "ban thành viên")
    user_id = parse_id(args["user_id"])
    target: hikari.User
    try:
        target = await ctx.app.rest.fetch_member(guild.id, user_id)
        _check_hierarchy(guild, invoker, bot, target)
    except hikari.NotFoundError:  # Không còn trong server vẫn ban được theo ID
        try:
            target = await ctx.app.rest.fetch_user(user_id)
        except hikari.NotFoundError:
            raise ToolError("Không tìm thấy người dùng này.") from None
    days = args.get("delete_message_days", 0)

    async def execute() -> None:
        await ctx.app.rest.ban_user(
            guild.id, target.id, delete_message_seconds=days * 86400, reason=_audit_reason(ctx, args)
        )

    summary = f"Ban {_label(target)}" + (f" và xoá tin nhắn {days} ngày gần nhất" if days else "")
    return ActionPlan(_with_reason(summary, args), execute, target.id)


async def _unban(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    guild, _, _ = await _actors(ctx, P.BAN_MEMBERS, "ban thành viên")
    try:
        ban = await ctx.app.rest.fetch_ban(guild.id, parse_id(args["user_id"]))
    except hikari.NotFoundError:
        raise ToolError("Người này không bị ban.") from None

    async def execute() -> None:
        await ctx.app.rest.unban_user(guild.id, ban.user.id, reason=_audit_reason(ctx, args))

    return ActionPlan(f"Gỡ ban cho {_label(ban.user)}", execute, ban.user.id)


async def _delete_messages(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    await require_channel_permission(ctx, P.MANAGE_MESSAGES, "quản lý tin nhắn")
    author = parse_id(args["user_id"]) if "user_id" in args else None
    count = args["count"]

    async def execute() -> str:
        cutoff = datetime.now(timezone.utc) - _BULK_DELETE_MAX_AGE + timedelta(minutes=5)
        found: list[hikari.Snowflake] = []
        async for message in ctx.app.rest.fetch_messages(
            ctx.message.channel_id, before=ctx.message.id
        ).limit(_DELETE_SCAN_LIMIT):
            if message.created_at < cutoff or len(found) >= count:
                break
            if not message.is_pinned and (author is None or message.author.id == author):
                found.append(message.id)
        if not found:
            raise ToolError("không có tin nào phù hợp trong 14 ngày gần đây")
        try:
            await ctx.app.rest.delete_messages(
                ctx.message.channel_id, found, reason=_audit_reason(ctx, args)
            )
        except hikari.BulkDeleteError as exc:
            raise ToolError(f"chỉ xoá được {len(exc.deleted_messages)}/{len(found)} tin") from exc
        return f"đã xoá {len(found)} tin"

    whose = f" của <@{author}>" if author else ""
    return ActionPlan(
        f"Xoá tối đa {count} tin nhắn gần nhất{whose} trong <#{ctx.message.channel_id}>", execute, author
    )


async def _pin(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    await require_channel_permission(ctx, P.PIN_MESSAGES, "ghim tin nhắn")
    message_id = parse_id(args["message_id"])
    try:
        message = await ctx.app.rest.fetch_message(ctx.message.channel_id, message_id)
    except hikari.NotFoundError:
        raise ToolError("Không có tin nhắn này trong kênh hiện tại.") from None

    async def execute() -> None:
        await ctx.app.rest.pin_message(ctx.message.channel_id, message.id)

    return ActionPlan(f"Ghim tin nhắn của {_label(message.author)}", execute)


async def _slowmode(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    channel = await require_channel_permission(ctx, P.MANAGE_CHANNELS, "quản lý kênh")
    if channel.id != ctx.message.channel_id:
        raise ToolError("Không hỗ trợ slowmode trong thread.")
    seconds = args["seconds"]

    async def execute() -> None:
        await ctx.app.rest.edit_channel(
            channel.id, rate_limit_per_user=seconds, reason=_audit_reason(ctx, args)
        )

    state = f"Đặt slowmode {seconds} giây" if seconds else "Tắt slowmode"
    return ActionPlan(f"{state} cho <#{channel.id}>", execute)


TOOLS = [
    Tool(
        "timeout_member",
        "Mute (timeout) một thành viên. Nếu người dùng không nêu thời gian thì dùng 10 phút.",
        {"user_id": _USER, "minutes": {"type": "integer", "minimum": 1, "maximum": 40320}, "reason": _REASON},
        ("user_id", "minutes"),
        prepare=_timeout,
        guild_only=True,
    ),
    Tool(
        "remove_timeout",
        "Gỡ mute (timeout) cho một thành viên.",
        {"user_id": _USER, "reason": _REASON},
        ("user_id",),
        prepare=_remove_timeout,
        guild_only=True,
    ),
    Tool(
        "add_role",
        "Thêm role cho một thành viên.",
        {"user_id": _USER, "role": {"type": "string", "description": "ID hoặc tên chính xác"}, "reason": _REASON},
        ("user_id", "role"),
        prepare=_add_role,
        guild_only=True,
    ),
    Tool(
        "remove_role",
        "Gỡ role khỏi một thành viên.",
        {"user_id": _USER, "role": {"type": "string", "description": "ID hoặc tên chính xác"}, "reason": _REASON},
        ("user_id", "role"),
        prepare=_remove_role,
        guild_only=True,
    ),
    Tool(
        "kick_member",
        "Kick một thành viên khỏi server.",
        {"user_id": _USER, "reason": _REASON},
        ("user_id",),
        prepare=_kick,
        dangerous=True,
        guild_only=True,
    ),
    Tool(
        "ban_member",
        "Ban một người khỏi server.",
        {
            "user_id": _USER,
            "delete_message_days": {"type": "integer", "minimum": 0, "maximum": 7, "description": "Mặc định 0"},
            "reason": _REASON,
        },
        ("user_id",),
        prepare=_ban,
        dangerous=True,
        guild_only=True,
    ),
    Tool(
        "unban_member",
        "Gỡ ban cho một người.",
        {"user_id": _USER, "reason": _REASON},
        ("user_id",),
        prepare=_unban,
        dangerous=True,
        guild_only=True,
    ),
    Tool(
        "delete_messages",
        "Xoá nhiều tin nhắn gần nhất trong kênh hiện tại, có thể chỉ của một người. Bỏ qua tin đã ghim.",
        {
            "count": {"type": "integer", "minimum": 1, "maximum": 100},
            "user_id": {"type": "string", "description": "Chỉ xoá tin của người này"},
            "reason": _REASON,
        },
        ("count",),
        prepare=_delete_messages,
        dangerous=True,
        guild_only=True,
    ),
    Tool(
        "pin_message",
        "Ghim một tin nhắn trong kênh hiện tại.",
        {"message_id": {"type": "string"}},
        ("message_id",),
        prepare=_pin,
        guild_only=True,
    ),
    Tool(
        "set_slowmode",
        "Đặt slowmode cho kênh hiện tại, 0 để tắt.",
        {"seconds": {"type": "integer", "minimum": 0, "maximum": 21600}, "reason": _REASON},
        ("seconds",),
        prepare=_slowmode,
        guild_only=True,
    ),
]
