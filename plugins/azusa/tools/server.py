"""plugins/azusa/tools/server.py — Read-only access to the current server and channel"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import hikari

from core.permissions import channel_permissions
from plugins.azusa.tools.registry import Tool, ToolContext, ToolError


def parse_id(value: str) -> int:
    digits = value.strip("<@!&#> ")
    if not digits.isascii() or not digits.isdigit() or not 15 <= len(digits) <= 20:
        raise ToolError(f"{value!r} không phải ID hợp lệ.")
    return int(digits)


def one_line(name: str) -> str:
    """Names are chosen by users: keep them on one line in prompts and summaries."""
    return " ".join(name.split())[:80]


def require_guild(ctx: ToolContext) -> hikari.GatewayGuild:
    if ctx.guild is None:
        raise ToolError("Chỉ dùng được trong server.")
    return ctx.guild


async def fetch_member(ctx: ToolContext, user_id: int) -> hikari.Member:
    guild = require_guild(ctx)
    try:
        return await ctx.app.rest.fetch_member(guild.id, user_id)
    except hikari.NotFoundError:
        raise ToolError(f"Không có thành viên với ID {user_id} trong server.") from None


async def permission_channel(ctx: ToolContext) -> hikari.PermissibleGuildChannel:
    """Channel whose overwrites apply here. Threads inherit from their parent."""
    channel = await ctx.app.rest.fetch_channel(ctx.message.channel_id)
    if isinstance(channel, hikari.GuildThreadChannel):
        channel = await ctx.app.rest.fetch_channel(channel.parent_id)
    if not isinstance(channel, hikari.PermissibleGuildChannel):
        raise ToolError("Không hỗ trợ loại kênh này.")
    return channel


async def require_channel_permission(
    ctx: ToolContext, permission: hikari.Permissions, label: str
) -> hikari.PermissibleGuildChannel:
    """Require a permission in the current channel from both the invoker and the bot."""
    guild = require_guild(ctx)
    channel = await permission_channel(ctx)
    invoker = await fetch_member(ctx, ctx.invoker.id)
    if not channel_permissions(guild, invoker, channel) & permission:
        raise ToolError(f"Người ra lệnh không có quyền {label}.")
    bot = guild.get_my_member()
    if bot is None or not channel_permissions(guild, bot, channel) & permission:
        raise ToolError(f"Bot không có quyền {label}.")
    return channel


async def _find_members(ctx: ToolContext, args: dict[str, Any]) -> str:
    guild = require_guild(ctx)
    query = args["name"].casefold().lstrip("@")
    found = []
    for member in guild.get_members().values():
        names = [n.casefold() for n in (member.nickname, member.global_name, member.username) if n]
        if any(query in n for n in names):
            found.append((query not in names, member))
    found.sort(key=lambda pair: (pair[0], pair[1].username))
    if not found:
        return "Không tìm thấy thành viên nào."
    lines = [
        f"- ID {m.id}: {one_line(m.display_name)} (@{m.username}){' [bot]' if m.is_bot else ''}"
        for _, m in found[:10]
    ]
    if len(found) > 10:
        lines.append(f"... và {len(found) - 10} người khác")
    return "\n".join(lines)


async def _member_info(ctx: ToolContext, args: dict[str, Any]) -> str:
    guild = require_guild(ctx)
    member = await fetch_member(ctx, parse_id(args["user_id"]))
    roles = [guild.get_role(r) for r in member.role_ids if r != guild.id]
    until = member.communication_disabled_until()
    return "\n".join([
        f"ID: {member.id}",
        f"Tên: {one_line(member.display_name)} (@{member.username})",
        f"Bot: {'có' if member.is_bot else 'không'}",
        f"Chủ server: {'có' if member.id == guild.owner_id else 'không'}",
        f"Tạo tài khoản: {member.created_at:%Y-%m-%d}",
        f"Vào server: {f'{member.joined_at:%Y-%m-%d}' if member.joined_at else 'không rõ'}",
        f"Role: {', '.join(one_line(r.name) for r in roles if r) or 'không có'}",
        f"Đang bị timeout đến: {until.isoformat() if until and until > datetime.now(timezone.utc) else 'không'}",
    ])


async def _list_roles(ctx: ToolContext, args: dict[str, Any]) -> str:
    guild = require_guild(ctx)
    roles = sorted(guild.get_roles().values(), key=lambda r: -r.position)
    return "\n".join(f"- ID {r.id}: {one_line(r.name)}" for r in roles if r.id != guild.id) or "Không có role."


async def _read_messages(ctx: ToolContext, args: dict[str, Any]) -> str:
    await require_channel_permission(ctx, hikari.Permissions.READ_MESSAGE_HISTORY, "đọc lịch sử tin nhắn")
    author = parse_id(args["user_id"]) if "user_id" in args else None
    limit = args.get("count", 20)
    iterator = ctx.app.rest.fetch_messages(ctx.message.channel_id, before=ctx.message.id).limit(
        200 if author else limit
    )
    lines: list[str] = []
    async for message in iterator:
        if author and message.author.id != author:
            continue
        text = message.content or " ".join(e.description for e in message.embeds if e.description)
        if message.attachments:
            text += f" [{len(message.attachments)} tệp đính kèm]"
        lines.append(
            f"[{message.created_at:%Y-%m-%d %H:%M} UTC | tin {message.id}] "
            f"{one_line(message.author.username)} (ID {message.author.id}): {' '.join(text.split())[:400]}"
        )
        if len(lines) >= limit:
            break
    if not lines:
        return "Không có tin nhắn nào."
    # Giữ các tin mới nhất nếu quá dài, rồi xếp theo thứ tự thời gian
    kept: list[str] = []
    size = 0
    for line in lines:
        size += len(line) + 1
        if size > 5500:
            break
        kept.append(line)
    return "\n".join(reversed(kept))


TOOLS = [
    Tool(
        "find_members",
        "Tìm thành viên trong server theo tên để lấy ID.",
        {"name": {"type": "string", "maxLength": 100}},
        ("name",),
        run=_find_members,
        guild_only=True,
    ),
    Tool(
        "get_member_info",
        "Xem thông tin một thành viên: role, ngày vào server, trạng thái timeout.",
        {"user_id": {"type": "string"}},
        ("user_id",),
        run=_member_info,
        guild_only=True,
    ),
    Tool("list_roles", "Liệt kê role trong server.", {}, run=_list_roles, guild_only=True),
    Tool(
        "read_messages",
        "Đọc tin nhắn gần đây trong kênh hiện tại, có thể lọc theo một người.",
        {
            "count": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Mặc định 20"},
            "user_id": {"type": "string", "description": "Chỉ lấy tin của người này"},
        },
        run=_read_messages,
        guild_only=True,
    ),
]
