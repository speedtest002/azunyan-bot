"""plugins/role/__init__.py — /role add (mọi server) + /role create, /role remove (chỉ AMQ)."""
from __future__ import annotations

import arc
import hikari
import lightbulb
from lightbulb.client import GatewayEnabledClient

from core.config import AMQ_GUILD_ID
from core.container import AppContainer
from core.permissions import guild_permissions
from plugins.role.repository import ColorRoleRepository
from plugins.role.service import (
    BotMissingPermissionsError,
    ColorRoleService,
    RoleHierarchyError,
    TooManyColorRolesError,
)

ALLOWED_ICON_TYPES = frozenset({"image/png", "image/jpeg", "image/jpg", "image/gif"})

# ── arc plugin + subcommand group ─────────────────────────────────────────────
arc_plugin = arc.GatewayPlugin("role-slash")
role_group = arc_plugin.include_slash_group("role", "Quản lý roles")


def plugin_setup(
    container: AppContainer,
    arc_client: arc.GatewayClient,
    lb_client: GatewayEnabledClient,
) -> None:
    if container.has(ColorRoleService):
        color_roles = container.resolve(ColorRoleService)
    else:
        repository = ColorRoleRepository(container.mongo.collection("color_roles"))
        color_roles = container.register(ColorRoleService, ColorRoleService(repository))

    arc_client.set_type_dependency(ColorRoleService, color_roles)
    lb_client.di.registry_for(lightbulb.di.Contexts.DEFAULT).register_value(ColorRoleService, color_roles)


@role_group.include
@arc.slash_subcommand("add", "Thêm role cho thành viên")
async def role_add(
    ctx: arc.GatewayContext,
    member: arc.Option[hikari.Member, arc.MemberParams("Member cần thêm role")],
    role: arc.Option[hikari.Role, arc.RoleParams("Role cần thêm")],
) -> None:
    guild = ctx.get_guild()
    if not guild:
        await ctx.respond("Không tìm thấy server.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    if not ctx.member or not guild_permissions(guild, ctx.member) & hikari.Permissions.MANAGE_ROLES:
        await ctx.respond("Bạn không có quyền dùng lệnh này.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    if role.id in member.role_ids:
        await ctx.respond(f"{member.mention} đã có role `{role.name}`.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    try:
        await ctx.client.rest.add_role_to_member(guild.id, member.id, role)
        await ctx.respond(f"Đã thêm role `{role.name}` cho {member.mention}.")
    except Exception as e:
        await ctx.respond(f"Lỗi: `{e}`", flags=hikari.MessageFlag.EPHEMERAL)


@role_group.include
@arc.slash_subcommand("create", "Chọn màu role cho riêng bạn (chỉ hỗ trợ server AMQ)")
async def role_create(
    ctx: arc.GatewayContext,
    color: arc.Option[hikari.Color, arc.ColorParams("Màu role theo sở thích")],
    icon: arc.Option[hikari.Attachment | None, arc.AttachmentParams("Icon role (PNG/JPG)")] = None,
    color_roles: ColorRoleService = arc.inject(),
) -> None:
    guild = ctx.get_guild()
    if not guild or guild.id != AMQ_GUILD_ID:
        await ctx.respond("Lệnh này chỉ hỗ trợ server AMQ.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    member = ctx.member
    if member is None:
        await ctx.respond("Không thể xác định thành viên.", flags=hikari.MessageFlag.EPHEMERAL)
        return

    icon_bytes: bytes | None = None
    if icon is not None:
        if icon.media_type not in ALLOWED_ICON_TYPES:
            await ctx.respond("Icon role phải là ảnh PNG, JPG hoặc GIF.", flags=hikari.MessageFlag.EPHEMERAL)
            return
        if "ROLE_ICONS" in guild.features:
            try:
                icon_bytes = await icon.read()
            except Exception:
                await ctx.respond("Không thể đọc file icon, vui lòng thử lại.", flags=hikari.MessageFlag.EPHEMERAL)
                return

    try:
        result = await color_roles.apply_color(
            rest=ctx.client.rest,
            guild=guild,
            member=member,
            color=color,
            icon=icon_bytes,
        )
    except BotMissingPermissionsError:
        await ctx.respond("Bot không có quyền `Quản lý role` trong server này.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    except RoleHierarchyError:
        await ctx.respond(
            "Bot không thể tạo/gán role màu vì role của bot không cao hơn role đích.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return
    except TooManyColorRolesError as exc:
        await ctx.respond(
            f"Server đã đạt giới hạn {exc.limit} role màu, không thể tạo thêm màu mới.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return
    except hikari.ForbiddenError:
        await ctx.respond("Bot không đủ quyền để tạo hoặc gán role.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    except Exception as e:
        await ctx.respond(f"Lỗi: {e}", flags=hikari.MessageFlag.EPHEMERAL)
        return

    color_hex = color.hex_code
    if result.already_had and not result.removed_roles:
        await ctx.respond(
            f"Bạn đã có role màu `{color_hex}` rồi.",
            flags=hikari.MessageFlag.EPHEMERAL,
        )
        return

    if result.created:
        lines = [f"🎨 Đã tạo và gán role {result.role.mention} (`{color_hex}`) cho bạn!"]
    else:
        lines = [f"🎨 Đã gán role {result.role.mention} (`{color_hex}`) cho bạn (role màu này đã tồn tại)."]
    if result.removed_roles:
        lines.append("Đã gỡ màu cũ: " + ", ".join(f"`{name}`" for name in result.removed_roles))
    if result.deleted_roles:
        lines.append("Đã xoá role màu không còn ai dùng: " + ", ".join(f"`{name}`" for name in result.deleted_roles))

    await ctx.respond("\n".join(lines), flags=hikari.MessageFlag.EPHEMERAL)


@role_group.include
@arc.slash_subcommand("remove", "Gỡ màu role của bạn (chỉ hỗ trợ server AMQ)")
async def role_remove(
    ctx: arc.GatewayContext,
    color_roles: ColorRoleService = arc.inject(),
) -> None:
    guild = ctx.get_guild()
    if not guild or guild.id != AMQ_GUILD_ID:
        await ctx.respond("Lệnh này chỉ hỗ trợ server AMQ.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    member = ctx.member
    if member is None:
        await ctx.respond("Không thể xác định thành viên.", flags=hikari.MessageFlag.EPHEMERAL)
        return

    try:
        result = await color_roles.remove_color(
            rest=ctx.client.rest,
            guild=guild,
            member=member,
        )
    except BotMissingPermissionsError:
        await ctx.respond("Bot không có quyền `Quản lý role` trong server này.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    except hikari.ForbiddenError:
        await ctx.respond("Bot không đủ quyền để gỡ role.", flags=hikari.MessageFlag.EPHEMERAL)
        return
    except Exception as e:
        await ctx.respond(f"Lỗi: {e}", flags=hikari.MessageFlag.EPHEMERAL)
        return

    if not result.removed_roles:
        await ctx.respond("Bạn chưa có role màu nào để gỡ.", flags=hikari.MessageFlag.EPHEMERAL)
        return

    lines = ["Đã gỡ màu role: " + ", ".join(f"`{name}`" for name in result.removed_roles)]
    if result.deleted_roles:
        lines.append("Đã xoá role màu không còn ai dùng: " + ", ".join(f"`{name}`" for name in result.deleted_roles))
    await ctx.respond("\n".join(lines), flags=hikari.MessageFlag.EPHEMERAL)


@arc.loader
def arc_loader(client: arc.GatewayClient) -> None:
    client.add_plugin(arc_plugin)


@arc.unloader
def arc_unloader(client: arc.GatewayClient) -> None:
    client.remove_plugin(arc_plugin)
