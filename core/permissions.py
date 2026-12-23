"""core/permissions.py — Discord permission and role hierarchy checks"""
from __future__ import annotations

import hikari

_ALL = hikari.Permissions.all_permissions()


def guild_permissions(guild: hikari.Guild, member: hikari.Member) -> hikari.Permissions:
    if member.id == guild.owner_id:
        return _ALL
    perms = hikari.Permissions.NONE
    for role_id in {guild.id, *member.role_ids}:
        role = guild.get_role(role_id)
        if role is not None:
            perms |= role.permissions
    return _ALL if perms & hikari.Permissions.ADMINISTRATOR else perms


def channel_permissions(
    guild: hikari.Guild,
    member: hikari.Member,
    channel: hikari.PermissibleGuildChannel,
) -> hikari.Permissions:
    """Guild permissions with channel overwrites applied. For threads pass the parent channel."""
    perms = guild_permissions(guild, member)
    if perms & hikari.Permissions.ADMINISTRATOR:
        return perms

    overwrites = channel.permission_overwrites
    if everyone := overwrites.get(guild.id):
        perms = (perms & ~everyone.deny) | everyone.allow

    allow = deny = hikari.Permissions.NONE
    for role_id in member.role_ids:
        if role_id != guild.id and (overwrite := overwrites.get(role_id)):
            allow |= overwrite.allow
            deny |= overwrite.deny
    perms = (perms & ~deny) | allow

    if own := overwrites.get(member.id):
        perms = (perms & ~own.deny) | own.allow
    return perms


def top_role_position(guild: hikari.Guild, member: hikari.Member) -> int:
    roles = (guild.get_role(role_id) for role_id in member.role_ids)
    return max((role.position for role in roles if role is not None), default=0)


def is_above_role(guild: hikari.Guild, actor: hikari.Member, role: hikari.Role) -> bool:
    return actor.id == guild.owner_id or top_role_position(guild, actor) > role.position


def is_above_member(guild: hikari.Guild, actor: hikari.Member, target: hikari.Member) -> bool:
    if target.id in (guild.owner_id, actor.id):
        return False
    return actor.id == guild.owner_id or top_role_position(guild, actor) > top_role_position(guild, target)
