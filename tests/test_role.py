"""Offline tests for plugins/role. Run: python -m unittest discover tests"""
from __future__ import annotations

import unittest
from types import SimpleNamespace as NS

import hikari

from plugins.role.service import (
    MAX_COLOR_ROLES,
    MAX_GUILD_ROLES,
    BotMissingPermissionsError,
    ColorRoleService,
    RoleHierarchyError,
    TooManyColorRolesError,
)

P = hikari.Permissions
GUILD_ID = 100_000_000_000_000_000
EVERYONE_ID = GUILD_ID
BOT_ID = GUILD_ID + 1
MEMBER_ID = GUILD_ID + 2
OTHER_ID = GUILD_ID + 3
BOT_ROLE_ID = GUILD_ID + 11


def make_role(role_id, name, color_hex="#FF5733", position=1, managed=False, perms=P.NONE):
    return NS(
        id=role_id,
        name=name,
        color=hikari.Color.of(color_hex),
        position=position,
        is_managed=managed,
        permissions=perms,
        mention=f"<@&{role_id}>",
    )


def make_member(user_id, *role_ids, top_position=1, perms=P.NONE):
    top = make_role(user_id, "top", color_hex="#000000", position=top_position)
    return NS(
        id=user_id,
        role_ids=[EVERYONE_ID, *role_ids],
        permissions=perms,
        get_top_role=lambda: top,
    )


class FakeRepo:
    def __init__(self):
        self.rows: dict[tuple[int, int], int] = {}
        self.deleted: list[int] = []

    async def get_by_color(self, guild_id, color):
        return self.rows.get((guild_id, color))

    async def upsert(self, guild_id, color, role_id):
        self.rows[(guild_id, color)] = role_id

    async def delete_by_role(self, guild_id, role_id):
        self.deleted.append(role_id)
        for key, rid in list(self.rows.items()):
            if key[0] == guild_id and rid == role_id:
                del self.rows[key]

    async def list_by_guild(self, guild_id):
        return [(color, rid) for (gid, color), rid in self.rows.items() if gid == guild_id]


class FakeRest:
    def __init__(self):
        self.created: list[tuple[int, dict]] = []
        self.added: list[tuple[int, int, object]] = []
        self.removed: list[tuple[int, int, object]] = []
        self.deleted_roles: list[tuple[int, object]] = []
        self._next_id = GUILD_ID + 500

    async def create_role(self, guild_id, **kwargs):
        self.created.append((guild_id, kwargs))
        role_id = self._next_id
        self._next_id += 1
        return make_role(role_id, kwargs.get("name", "role"), f"#{int(kwargs['color']):06X}")

    async def add_role_to_member(self, guild_id, member_id, role):
        self.added.append((guild_id, member_id, role))

    async def remove_role_from_member(self, guild_id, member_id, role):
        self.removed.append((guild_id, member_id, role))

    async def delete_role(self, guild_id, role):
        self.deleted_roles.append((guild_id, role))


def make_world(*extra_roles, member_role_ids=(), extra_members=()):
    everyone = make_role(EVERYONE_ID, "@everyone", color_hex="#000000", position=0)
    bot_role = make_role(BOT_ROLE_ID, "bot", color_hex="#000000", position=10, perms=P.MANAGE_ROLES)
    roles = {EVERYONE_ID: everyone, BOT_ROLE_ID: bot_role}
    for role in extra_roles:
        roles[role.id] = role

    bot_member = make_member(BOT_ID, BOT_ROLE_ID, top_position=10, perms=P.MANAGE_ROLES)
    member = make_member(MEMBER_ID, *member_role_ids, top_position=1)
    members = {BOT_ID: bot_member, MEMBER_ID: member}
    for extra in extra_members:
        members[extra.id] = extra

    guild = NS(
        id=GUILD_ID,
        owner_id=GUILD_ID + 999,
        features=("ROLE_ICONS",),
        get_role=roles.get,
        get_roles=lambda: roles,
        get_members=lambda: members,
        get_my_member=lambda: bot_member,
    )
    repo = FakeRepo()
    rest = FakeRest()
    return NS(
        guild=guild,
        rest=rest,
        repo=repo,
        service=ColorRoleService(repo),
        member=member,
        bot=bot_member,
        roles=roles,
        members=members,
    )


class ApplyColorTests(unittest.IsolatedAsyncioTestCase):
    async def test_creates_role_and_assigns(self):
        w = make_world()
        color = hikari.Color.of("#FF5733")

        res = await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=color)

        self.assertTrue(res.created)
        self.assertFalse(res.already_had)
        self.assertEqual(res.role.name, "#FF5733")
        self.assertEqual(len(w.rest.created), 1)
        guild_id, kwargs = w.rest.created[0]
        self.assertEqual(guild_id, GUILD_ID)
        self.assertEqual(kwargs["name"], "#FF5733")
        self.assertEqual(kwargs["permissions"], P.NONE)
        self.assertFalse(kwargs["mentionable"])
        self.assertIs(kwargs["icon"], hikari.UNDEFINED)
        self.assertEqual(w.rest.added, [(GUILD_ID, MEMBER_ID, res.role)])
        self.assertEqual(await w.repo.get_by_color(GUILD_ID, int(color)), res.role.id)

    async def test_passes_icon_when_creating(self):
        w = make_world()
        color = hikari.Color.of("#FF5733")

        await w.service.apply_color(
            rest=w.rest, guild=w.guild, member=w.member, color=color, icon=b"png-bytes"
        )

        self.assertEqual(w.rest.created[0][1]["icon"], b"png-bytes")

    async def test_reuses_existing_role_of_same_color(self):
        color = hikari.Color.of("#FF5733")
        existing = make_role(GUILD_ID + 21, "#FF5733", color_hex="#FF5733")
        w = make_world(existing)
        w.repo.rows[(GUILD_ID, int(color))] = existing.id

        res = await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=color)

        self.assertFalse(res.created)
        self.assertEqual(res.role, existing)
        self.assertEqual(w.rest.created, [])
        self.assertEqual(w.rest.added, [(GUILD_ID, MEMBER_ID, existing)])

    async def test_already_has_same_color(self):
        color = hikari.Color.of("#FF5733")
        existing = make_role(GUILD_ID + 21, "#FF5733", color_hex="#FF5733")
        w = make_world(existing, member_role_ids=(existing.id,))
        w.repo.rows[(GUILD_ID, int(color))] = existing.id

        res = await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=color)

        self.assertTrue(res.already_had)
        self.assertFalse(res.created)
        self.assertEqual(w.rest.added, [])
        self.assertEqual(w.rest.removed, [])

    async def test_switches_color_and_deletes_empty_old_role(self):
        old_color = hikari.Color.of("#111111")
        old_role = make_role(GUILD_ID + 21, "#111111", color_hex="#111111")
        w = make_world(old_role, member_role_ids=(old_role.id,))
        w.repo.rows[(GUILD_ID, int(old_color))] = old_role.id

        new_color = hikari.Color.of("#00AAFF")
        res = await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=new_color)

        self.assertTrue(res.created)
        self.assertEqual(res.removed_roles, ["#111111"])
        self.assertEqual(res.deleted_roles, ["#111111"])
        self.assertEqual(w.rest.removed, [(GUILD_ID, MEMBER_ID, old_role)])
        self.assertEqual(w.rest.deleted_roles, [(GUILD_ID, old_role)])
        self.assertNotIn((GUILD_ID, int(old_color)), w.repo.rows)
        self.assertEqual(w.rest.added, [(GUILD_ID, MEMBER_ID, res.role)])

    async def test_switches_color_but_keeps_old_role_held_by_others(self):
        old_color = hikari.Color.of("#111111")
        old_role = make_role(GUILD_ID + 21, "#111111", color_hex="#111111")
        other = make_member(OTHER_ID, old_role.id, top_position=1)
        w = make_world(old_role, member_role_ids=(old_role.id,), extra_members=(other,))
        w.repo.rows[(GUILD_ID, int(old_color))] = old_role.id

        res = await w.service.apply_color(
            rest=w.rest, guild=w.guild, member=w.member, color=hikari.Color.of("#00AAFF")
        )

        self.assertEqual(res.removed_roles, ["#111111"])
        self.assertEqual(res.deleted_roles, [])
        self.assertEqual(w.rest.deleted_roles, [])
        self.assertIn((GUILD_ID, int(old_color)), w.repo.rows)

    async def test_stale_record_for_deleted_role_is_cleaned_and_recreated(self):
        color = hikari.Color.of("#FF5733")
        w = make_world()
        w.repo.rows[(GUILD_ID, int(color))] = GUILD_ID + 999

        res = await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=color)

        self.assertTrue(res.created)
        self.assertIn(GUILD_ID + 999, w.repo.deleted)
        self.assertEqual(await w.repo.get_by_color(GUILD_ID, int(color)), res.role.id)

    async def test_role_color_changed_outside_bot_is_treated_as_stale(self):
        color = hikari.Color.of("#FF5733")
        tampered = make_role(GUILD_ID + 21, "#FF5733", color_hex="#123456")
        w = make_world(tampered)
        w.repo.rows[(GUILD_ID, int(color))] = tampered.id

        res = await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=color)

        self.assertTrue(res.created)
        self.assertIn(tampered.id, w.repo.deleted)
        self.assertNotEqual(res.role.id, tampered.id)

    async def test_rejects_when_managed_role_limit_reached(self):
        extra_roles = []
        w = make_world()
        for i in range(MAX_COLOR_ROLES):
            color_value = i + 1
            role = make_role(GUILD_ID + 1000 + i, f"#{color_value:06X}", color_hex=f"#{color_value:06X}")
            extra_roles.append(role)
            w.roles[role.id] = role
            w.repo.rows[(GUILD_ID, color_value)] = role.id

        with self.assertRaises(TooManyColorRolesError) as ctx:
            await w.service.apply_color(
                rest=w.rest, guild=w.guild, member=w.member, color=hikari.Color.of("#FF5733")
            )
        self.assertEqual(ctx.exception.limit, MAX_COLOR_ROLES)
        self.assertEqual(w.rest.created, [])

    async def test_rejects_when_guild_role_limit_reached(self):
        w = make_world()
        for i in range(MAX_GUILD_ROLES - len(w.roles)):
            w.roles[GUILD_ID + 3000 + i] = make_role(GUILD_ID + 3000 + i, "filler", color_hex="#000000")

        with self.assertRaises(TooManyColorRolesError) as ctx:
            await w.service.apply_color(
                rest=w.rest, guild=w.guild, member=w.member, color=hikari.Color.of("#FF5733")
            )
        self.assertEqual(ctx.exception.limit, MAX_GUILD_ROLES)

    async def test_requires_bot_manage_roles_permission(self):
        w = make_world()
        w.roles[BOT_ROLE_ID].permissions = P.NONE

        with self.assertRaises(BotMissingPermissionsError):
            await w.service.apply_color(
                rest=w.rest, guild=w.guild, member=w.member, color=hikari.Color.of("#FF5733")
            )

    async def test_rejects_existing_role_not_below_bot_top_role(self):
        color = hikari.Color.of("#FF5733")
        high_role = make_role(GUILD_ID + 21, "#FF5733", color_hex="#FF5733", position=10)
        w = make_world(high_role)
        w.repo.rows[(GUILD_ID, int(color))] = high_role.id

        with self.assertRaises(RoleHierarchyError):
            await w.service.apply_color(rest=w.rest, guild=w.guild, member=w.member, color=color)

    async def test_rejects_creating_when_bot_has_no_role_above_everyone(self):
        w = make_world()
        w.roles[EVERYONE_ID].permissions = P.MANAGE_ROLES
        w.bot.role_ids = [EVERYONE_ID]

        with self.assertRaises(RoleHierarchyError):
            await w.service.apply_color(
                rest=w.rest, guild=w.guild, member=w.member, color=hikari.Color.of("#FF5733")
            )
        self.assertEqual(w.rest.created, [])


class RemoveColorTests(unittest.IsolatedAsyncioTestCase):
    async def test_removes_member_roles_and_deletes_empty_ones(self):
        color = hikari.Color.of("#FF5733")
        role = make_role(GUILD_ID + 21, "#FF5733", color_hex="#FF5733")
        w = make_world(role, member_role_ids=(role.id,))
        w.repo.rows[(GUILD_ID, int(color))] = role.id

        res = await w.service.remove_color(rest=w.rest, guild=w.guild, member=w.member)

        self.assertEqual(res.removed_roles, ["#FF5733"])
        self.assertEqual(res.deleted_roles, ["#FF5733"])
        self.assertEqual(w.rest.removed, [(GUILD_ID, MEMBER_ID, role)])
        self.assertEqual(w.rest.deleted_roles, [(GUILD_ID, role)])
        self.assertNotIn((GUILD_ID, int(color)), w.repo.rows)

    async def test_keeps_role_when_other_member_holds_it(self):
        color = hikari.Color.of("#FF5733")
        role = make_role(GUILD_ID + 21, "#FF5733", color_hex="#FF5733")
        other = make_member(OTHER_ID, role.id, top_position=1)
        w = make_world(role, member_role_ids=(role.id,), extra_members=(other,))
        w.repo.rows[(GUILD_ID, int(color))] = role.id

        res = await w.service.remove_color(rest=w.rest, guild=w.guild, member=w.member)

        self.assertEqual(res.removed_roles, ["#FF5733"])
        self.assertEqual(res.deleted_roles, [])
        self.assertEqual(w.rest.deleted_roles, [])
        self.assertIn((GUILD_ID, int(color)), w.repo.rows)

    async def test_no_managed_roles_is_noop(self):
        w = make_world()

        res = await w.service.remove_color(rest=w.rest, guild=w.guild, member=w.member)

        self.assertEqual(res.removed_roles, [])
        self.assertEqual(res.deleted_roles, [])
        self.assertEqual(w.rest.removed, [])
        self.assertEqual(w.rest.deleted_roles, [])

    async def test_prunes_stale_records(self):
        color = hikari.Color.of("#FF5733")
        w = make_world()
        w.repo.rows[(GUILD_ID, int(color))] = GUILD_ID + 999

        res = await w.service.remove_color(rest=w.rest, guild=w.guild, member=w.member)

        self.assertEqual(res.removed_roles, [])
        self.assertEqual(w.repo.rows, {})
