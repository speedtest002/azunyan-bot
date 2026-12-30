"""plugins/role/service.py — pool of bot-managed color roles (one role per distinct color)."""
from __future__ import annotations

from dataclasses import dataclass, field

import hikari

from plugins.role.repository import ColorRoleRepository

MAX_COLOR_ROLES = 150
MAX_GUILD_ROLES = 250


class ColorRoleError(Exception):
    """Base domain error for color role management."""


class BotMissingPermissionsError(ColorRoleError):
    """The bot does not have MANAGE_ROLES in the guild."""


class RoleHierarchyError(ColorRoleError):
    """The target role is not below the bot's top role."""


class TooManyColorRolesError(ColorRoleError):
    """The guild cannot hold more bot-managed color roles."""

    def __init__(self, limit: int) -> None:
        super().__init__(f"Color role limit reached ({limit}).")
        self.limit = limit


@dataclass(slots=True)
class ApplyColorResult:
    role: hikari.Role
    created: bool
    already_had: bool
    removed_roles: list[str] = field(default_factory=list)
    deleted_roles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class RemoveColorResult:
    removed_roles: list[str] = field(default_factory=list)
    deleted_roles: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ColorRoleService:
    repository: ColorRoleRepository

    async def apply_color(
        self,
        *,
        rest: hikari.api.RESTClient,
        guild: hikari.GatewayGuild,
        member: hikari.Member,
        color: hikari.Color,
        icon: bytes | None = None,
    ) -> ApplyColorResult:
        """Assign a color role to the member, creating/reusing the matching pool role."""
        my_member = self._require_manage_roles(guild)

        color_value = int(color)
        role = await self._find_managed_role(guild, color_value)
        created = False

        if role is not None:
            # Reusing an existing role: it must sit strictly below the bot's top role.
            if role.position >= self._top_position(my_member):
                raise RoleHierarchyError()
        else:
            await self._ensure_role_budget(guild)
            if self._top_position(my_member) < 1:
                raise RoleHierarchyError()

            role = await rest.create_role(
                guild.id,
                name=color.hex_code,
                color=color,
                icon=icon if icon is not None else hikari.UNDEFINED,
                permissions=hikari.Permissions.NONE,
                mentionable=False,
            )
            await self.repository.upsert(guild.id, color_value, int(role.id))
            created = True

        already_had = int(role.id) in member.role_ids
        removed_roles: list[str] = []
        deleted_roles: list[str] = []

        for _, role_id in await self.repository.list_by_guild(guild.id):
            if role_id == int(role.id):
                continue

            old_role = guild.get_role(role_id)
            if old_role is None:
                # Role was deleted outside the bot; drop the stale record.
                await self.repository.delete_by_role(guild.id, role_id)
                continue

            if role_id not in member.role_ids:
                continue

            await rest.remove_role_from_member(guild.id, member.id, old_role)
            removed_roles.append(old_role.name)
            if await self._maybe_delete_empty_role(rest, guild, old_role, exclude_member_id=member.id):
                deleted_roles.append(old_role.name)

        if not already_had:
            await rest.add_role_to_member(guild.id, member.id, role)

        return ApplyColorResult(
            role=role,
            created=created,
            already_had=already_had,
            removed_roles=removed_roles,
            deleted_roles=deleted_roles,
        )

    async def remove_color(
        self,
        *,
        rest: hikari.api.RESTClient,
        guild: hikari.GatewayGuild,
        member: hikari.Member,
    ) -> RemoveColorResult:
        """Remove all bot-managed color roles from the member, deleting empty roles."""
        self._require_manage_roles(guild)

        removed_roles: list[str] = []
        deleted_roles: list[str] = []

        for _, role_id in await self.repository.list_by_guild(guild.id):
            role = guild.get_role(role_id)
            if role is None:
                await self.repository.delete_by_role(guild.id, role_id)
                continue

            if role_id not in member.role_ids:
                continue

            await rest.remove_role_from_member(guild.id, member.id, role)
            removed_roles.append(role.name)
            if await self._maybe_delete_empty_role(rest, guild, role, exclude_member_id=member.id):
                deleted_roles.append(role.name)

        return RemoveColorResult(removed_roles=removed_roles, deleted_roles=deleted_roles)

    def _require_manage_roles(self, guild: hikari.GatewayGuild) -> hikari.Member:
        my_member = guild.get_my_member()
        if my_member is None or not my_member.permissions & hikari.Permissions.MANAGE_ROLES:
            raise BotMissingPermissionsError()
        return my_member

    @staticmethod
    def _top_position(member: hikari.Member) -> int:
        top_role = member.get_top_role()
        return top_role.position if top_role is not None else 0

    async def _find_managed_role(self, guild: hikari.GatewayGuild, color_value: int) -> hikari.Role | None:
        role_id = await self.repository.get_by_color(guild.id, color_value)
        if role_id is None:
            return None

        role = guild.get_role(role_id)
        if role is None or role.is_managed or int(role.color) != color_value:
            # Role was deleted or modified outside the bot; forget the record.
            await self.repository.delete_by_role(guild.id, role_id)
            return None
        return role

    async def _ensure_role_budget(self, guild: hikari.GatewayGuild) -> None:
        if len(guild.get_roles()) >= MAX_GUILD_ROLES:
            raise TooManyColorRolesError(MAX_GUILD_ROLES)

        alive = 0
        for _, role_id in await self.repository.list_by_guild(guild.id):
            if guild.get_role(role_id) is None:
                await self.repository.delete_by_role(guild.id, role_id)
                continue
            alive += 1

        if alive >= MAX_COLOR_ROLES:
            raise TooManyColorRolesError(MAX_COLOR_ROLES)

    async def _maybe_delete_empty_role(
        self,
        rest: hikari.api.RESTClient,
        guild: hikari.GatewayGuild,
        role: hikari.Role,
        *,
        exclude_member_id: int,
    ) -> bool:
        my_member = guild.get_my_member()
        if my_member is None or role.position >= self._top_position(my_member):
            return False

        # Member cache lags behind the REST removal, so ignore the member we just updated.
        held = any(
            role.id in member.role_ids
            for user_id, member in guild.get_members().items()
            if user_id != exclude_member_id
        )
        if held:
            return False

        await rest.delete_role(guild.id, role)
        await self.repository.delete_by_role(guild.id, int(role.id))
        return True
