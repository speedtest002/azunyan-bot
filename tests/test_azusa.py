"""Offline tests for plugins/azusa. Run: python -m unittest discover tests"""
from __future__ import annotations

import asyncio
import json
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import hikari
from google.genai import types

import plugins.azusa as azusa
from core import permissions
from core.prefix import PrefixClient
from plugins.azusa import agent, memory, views
from plugins.azusa.config import AgentConfig, AgentSettings, ModelConfig, ProviderConfig, parse_config
from plugins.azusa.providers import openai_compat
from plugins.azusa.providers.base import (
    ContentBlockedError,
    Deadline,
    DeadlineExceededError,
    Message,
    ToolCall,
    Turn,
)
from plugins.azusa.providers.gemini import GeminiSession
from plugins.azusa.tools import REGISTRY
from plugins.azusa.tools.registry import Tool, ToolContext, ToolError, validate_args
from plugins.calculate.core import format_result
from tests.fakes import PROMPTS

P = hikari.Permissions
GUILD = 100_000_000_000_000_000
OWNER, BOT, MOD, USER, OTHER, PEER = (GUILD + i for i in range(1, 7))
R_BOT, R_MOD, R_LOW, R_ADMIN_LOW, R_HIGH = (GUILD + i for i in range(11, 16))
CHANNEL, MSG = GUILD + 21, GUILD + 22


def role(role_id, position, perms=P.NONE, name="role", managed=False):
    return NS(id=role_id, position=position, permissions=perms, name=name, is_managed=managed)


def member(user_id, *roles):
    m = MagicMock(spec=hikari.Member)
    m.id = user_id
    m.role_ids = [GUILD, *roles]
    m.display_name = m.username = f"user{user_id - GUILD}"
    m.mention = f"<@{user_id}>"
    return m


class World:
    """A small fake server whose REST calls are recorded."""

    def __init__(self):
        mod = P.MODERATE_MEMBERS | P.KICK_MEMBERS | P.BAN_MEMBERS | P.MANAGE_ROLES | P.MANAGE_MESSAGES
        roles = [
            role(GUILD, 0, P.VIEW_CHANNEL | P.READ_MESSAGE_HISTORY, "@everyone"),
            role(R_LOW, 1, name="Member"),
            role(R_ADMIN_LOW, 2, P.MANAGE_MESSAGES, "Helper"),
            role(R_MOD, 5, mod, "Mod"),
            role(R_HIGH, 8, name="VIP"),
            role(R_BOT, 10, mod, "Bot"),
        ]
        self.members = {
            OWNER: member(OWNER), BOT: member(BOT, R_BOT), MOD: member(MOD, R_MOD),
            USER: member(USER, R_LOW), OTHER: member(OTHER), PEER: member(PEER, R_MOD),
        }
        by_id = {hikari.Snowflake(r.id): r for r in roles}
        self.guild = MagicMock(id=GUILD, owner_id=OWNER)
        self.guild.get_role = by_id.get
        self.guild.get_roles.return_value = by_id
        self.guild.get_my_member.return_value = self.members[BOT]
        self.guild.get_members.return_value = self.members
        self.rest = AsyncMock()
        self.rest.fetch_member.side_effect = self._fetch_member
        self.channel = MagicMock(spec=hikari.GuildTextChannel, id=CHANNEL, permission_overwrites={})
        self.rest.fetch_channel.return_value = self.channel

    async def _fetch_member(self, guild_id, user_id):
        if user_id not in self.members:
            raise hikari.NotFoundError("", {}, b"", "")
        return self.members[user_id]

    def ctx(self, invoker=MOD, *, answer="yes", untrusted=(), replied=None, settings=None, guild=True):
        self.confirm = AsyncMock(return_value=answer)
        return ToolContext(
            app=NS(rest=self.rest),
            config=AgentConfig(settings=settings or AgentSettings()),
            prompts=PROMPTS,
            http=None,
            message=NS(id=MSG, channel_id=CHANNEL),
            invoker=self.members[invoker],
            guild=self.guild if guild else None,
            confirm=self.confirm,
            deadline=Deadline(60),
            replied_author_id=replied,
            untrusted=set(untrusted),
        )


def call(name, /, **args):
    return ToolCall("c1", name, args)


def mute(target, minutes=10):
    return call("timeout_member", user_id=str(target), minutes=minutes)


class ModerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.w = World()

    async def test_direct_mute_runs_without_confirmation(self):
        ctx = self.w.ctx()
        self.assertIn("Đã thực hiện", await REGISTRY.call(ctx, mute(USER)))
        self.w.confirm.assert_not_awaited()
        kwargs = self.w.rest.edit_member.await_args.kwargs
        until = kwargs["communication_disabled_until"] - datetime.now(timezone.utc)
        self.assertAlmostEqual(until.total_seconds(), 600, delta=5)
        self.assertIn(str(MOD), kwargs["reason"])
        self.assertTrue(ctx.actions[0].startswith("✅"))

    async def test_refused_targets_and_invokers(self):
        cases = [
            (USER, OTHER, "không có quyền"),
            (MOD, MOD, "chính mình"),
            (MOD, BOT, "chính bot"),
            (MOD, OWNER, "chủ server"),
            (MOD, PEER, "không cao hơn"),
            (MOD, GUILD + 99, "Không có thành viên"),
        ]
        for invoker, target, expected in cases:
            for name in ("timeout_member", "kick_member"):
                extra = {"minutes": 5} if name == "timeout_member" else {}
                with self.subTest(name=name, expected=expected):
                    ctx = self.w.ctx(invoker)
                    self.assertIn(expected, await REGISTRY.call(ctx, call(name, user_id=str(target), **extra)))
                    self.assertEqual(ctx.actions, [])
                    self.w.confirm.assert_not_awaited()
        self.w.rest.edit_member.assert_not_awaited()
        self.w.rest.kick_user.assert_not_awaited()

    async def test_ban_checks_hierarchy_too(self):
        self.assertIn("không cao hơn", await REGISTRY.call(self.w.ctx(), call("ban_member", user_id=str(PEER))))
        self.w.rest.ban_user.assert_not_awaited()

    async def test_bot_without_permission(self):
        self.w.members[BOT].role_ids = [GUILD]
        self.assertIn("Bot không có quyền", await REGISTRY.call(self.w.ctx(), mute(USER)))

    async def test_dangerous_actions_need_confirmation(self):
        for name, method in (("kick_member", "kick_user"), ("ban_member", "ban_user")):
            for answer in ("no", "timeout"):
                ctx = self.w.ctx(answer=answer)
                self.assertIn("KHÔNG thực hiện", await REGISTRY.call(ctx, call(name, user_id=str(USER))))
                self.assertTrue(ctx.actions[0].startswith("🚫"))
            getattr(self.w.rest, method).assert_not_awaited()
            ctx = self.w.ctx(answer="yes")
            self.assertIn("Đã thực hiện", await REGISTRY.call(ctx, call(name, user_id=str(USER))))
            getattr(self.w.rest, method).assert_awaited_once()

    async def test_permission_lost_while_confirming(self):
        ctx = self.w.ctx()

        async def confirm(_):
            self.w.members[MOD].role_ids = [GUILD]
            return "yes"

        ctx.confirm = confirm
        self.assertIn("không có quyền", await REGISTRY.call(ctx, call("kick_member", user_id=str(USER))))
        self.w.rest.kick_user.assert_not_awaited()

    async def test_reply_target_rule(self):
        # "mute thằng này": đúng tác giả tin được reply thì chạy ngay
        ctx = self.w.ctx(untrusted={"reply"}, replied=USER)
        await REGISTRY.call(ctx, mute(USER))
        self.w.confirm.assert_not_awaited()
        cases = [
            ({"reply"}, mute(OTHER)),
            ({"reply", "image"}, mute(USER)),
            ({"reply"}, call("add_role", user_id=str(USER), role="Helper")),
            ({"read_messages"}, mute(USER)),
            ({"history"}, mute(USER)),
        ]
        for untrusted, tool_call in cases:
            with self.subTest(untrusted=untrusted, tool=tool_call.name):
                await REGISTRY.call(self.w.ctx(untrusted=untrusted, replied=USER, answer="no"), tool_call)
                self.w.confirm.assert_awaited_once()

    async def test_reading_makes_later_actions_need_confirmation(self):
        ctx = self.w.ctx(answer="no")
        self.assertIn(str(USER), await REGISTRY.call(ctx, call("find_members", name="user4")))
        await REGISTRY.call(ctx, mute(USER))
        self.w.confirm.assert_awaited_once()

    async def test_roles(self):
        self.assertIn("Đã thực hiện", await REGISTRY.call(self.w.ctx(), call("add_role", user_id=str(OTHER), role="member")))
        self.w.confirm.assert_not_awaited()
        ctx = self.w.ctx(answer="no")
        await REGISTRY.call(ctx, call("add_role", user_id=str(OTHER), role="Helper"))
        self.w.confirm.assert_awaited_once()  # role có quyền quản trị
        for name in ("VIP", "Mod"):
            result = await REGISTRY.call(self.w.ctx(), call("add_role", user_id=str(OTHER), role=name))
            self.assertIn("không thấp hơn", result)
        self.assertEqual(self.w.rest.add_role_to_member.await_count, 1)

    async def test_no_duplicate_and_action_limit(self):
        ctx = self.w.ctx(settings=AgentSettings(max_actions=2))
        await REGISTRY.call(ctx, mute(USER))
        self.assertIn("không chạy lại", await REGISTRY.call(ctx, mute(USER)))
        self.assertEqual(self.w.rest.edit_member.await_count, 1)
        await REGISTRY.call(ctx, mute(USER, 20))
        self.assertIn("giới hạn", await REGISTRY.call(ctx, mute(USER, 30)))
        self.assertEqual(self.w.rest.edit_member.await_count, 2)

    async def test_discord_failure_is_recorded(self):
        self.w.rest.edit_member.side_effect = hikari.ForbiddenError("", {}, b"", "")
        ctx = self.w.ctx()
        self.assertIn("không đủ quyền", await REGISTRY.call(ctx, mute(USER)))
        self.assertTrue(ctx.actions[0].startswith("❌"))

    async def test_dm_has_no_server_tools(self):
        ctx = self.w.ctx(guild=False)
        names = {t.name for t in REGISTRY.available(ctx)}
        self.assertIn("calculate", names)
        self.assertNotIn("timeout_member", names)
        self.assertIn("không dùng được", await REGISTRY.call(ctx, mute(USER)))

    async def test_disabled_tool(self):
        ctx = self.w.ctx()
        ctx.config = AgentConfig(disabled_tools=frozenset({"timeout_member"}))
        self.assertIn("không dùng được", await REGISTRY.call(ctx, mute(USER)))

    def fake_history(self, *messages):
        class Iterator:
            def limit(self, n):
                self.n = n
                return self

            async def __aiter__(self):
                for m in messages[: self.n]:
                    yield m

        self.w.rest.fetch_messages = MagicMock(return_value=Iterator())

    async def test_delete_messages(self):
        now = datetime.now(timezone.utc)

        def msg(i, author, pinned=False, when=now):
            return NS(id=i, author=NS(id=author), is_pinned=pinned, created_at=when)

        old = datetime(2020, 1, 1, tzinfo=timezone.utc)
        self.fake_history(msg(1, USER), msg(2, OTHER), msg(3, USER, True), msg(4, USER), msg(5, USER, when=old))
        ctx = self.w.ctx()
        result = await REGISTRY.call(ctx, call("delete_messages", count=10, user_id=str(USER)))
        self.assertIn("đã xoá 2 tin", result)
        self.w.confirm.assert_awaited_once()
        self.assertEqual(self.w.rest.delete_messages.await_args.args[1], [1, 4])
        self.assertIn("không có quyền", await REGISTRY.call(self.w.ctx(USER), call("delete_messages", count=5)))

    def test_channel_overwrites(self):
        w = self.w
        w.channel.permission_overwrites = {
            GUILD: NS(allow=P.NONE, deny=P.VIEW_CHANNEL),
            R_LOW: NS(allow=P.VIEW_CHANNEL, deny=P.NONE),
        }
        self.assertFalse(permissions.channel_permissions(w.guild, w.members[OTHER], w.channel) & P.VIEW_CHANNEL)
        self.assertTrue(permissions.channel_permissions(w.guild, w.members[USER], w.channel) & P.VIEW_CHANNEL)
        self.assertTrue(permissions.channel_permissions(w.guild, w.members[OWNER], w.channel) & P.VIEW_CHANNEL)


class ValidationTests(unittest.TestCase):
    def test_all_schemas_are_consistent(self):
        for tool in REGISTRY._tools.values():
            self.assertTrue(set(tool.required) <= set(tool.properties), tool.name)
            self.assertNotEqual(tool.run is None, tool.prepare is None, tool.name)

    def test_validate(self):
        tool = Tool("t", "", {"n": {"type": "integer", "minimum": 1, "maximum": 5}, "s": {"type": "string"}}, ("n",))
        self.assertEqual(validate_args(tool, {"n": "3", "s": 123}), {"n": 3, "s": "123"})
        self.assertEqual(validate_args(tool, {"n": 2.0, "s": None}), {"n": 2})
        for bad in (None, {}, {"n": 9}, {"n": "x"}, {"n": 1.5}, {"n": True}, {"n": 1, "z": 1}, {"n": 1, "s": []}):
            with self.assertRaises(ToolError, msg=str(bad)):
                validate_args(tool, bad)

    def test_calculator(self):
        self.assertTrue(format_result("1+2x3", 2).endswith("= 7"))
        self.assertTrue(format_result("2^10", 2).endswith("= 1024"))
        for bad in ("().__class__", "9**9**9", "pow", "'a'*9", "sqrt.__call__(4)"):
            self.assertTrue(format_result(bad, 2).startswith("Lỗi"), bad)


class ConfigTests(unittest.TestCase):
    def test_provider_without_key_is_skipped(self):
        raw = {
            "providers": {"x": {"base_url": "http://x", "api_key_env": "AZUSA_TEST_MISSING"}},
            "models": [{"model": "a", "provider": "x"}, {"model": "b"}, {"model": "c", "enabled": False}],
            "settings": {"max_steps": 2, "max_actions": -1},
        }
        with self.assertLogs("azunyan.azusa", "WARNING"):
            config = parse_config(raw)
        self.assertEqual([m.key for m in config.models], ["gemini:b"])
        self.assertEqual((config.settings.max_steps, config.settings.max_actions), (2, 3))


def sse(*chunks):
    body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    return body.encode()


def delta(finish=None, **fields):
    return {"id": "x", "object": "chat.completion.chunk", "created": 0, "model": "m",
            "choices": [{"index": 0, "delta": fields, "finish_reason": finish}]}


def fragment(index=None, id=None, name=None, arguments=None):
    return {"index": index, "id": id, "type": "function", "function": {"name": name, "arguments": arguments}}


async def ignore(*_):
    pass


class OpenAITests(unittest.IsolatedAsyncioTestCase):
    """Runs the real SDK against a local HTTP server."""

    async def asyncSetUp(self):
        self.replies, self.requests = [], []

        async def handle(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            length = next(int(l.split(":")[1]) for l in head.splitlines() if l.lower().startswith("content-length"))
            self.requests.append(json.loads(await reader.readexactly(length)))
            status, body = self.replies.pop(0)
            kind = "text/event-stream" if status == 200 else "application/json"
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n".encode() + body
            )
            await writer.drain()
            writer.close()

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.model = ModelConfig("m", "m", ProviderConfig("local", "openai", f"http://127.0.0.1:{port}/v1"))

    async def asyncTearDown(self):
        await openai_compat.close_clients()
        self.server.close()

    def session(self, messages=None):
        tools = [REGISTRY._tools["calculate"].spec]
        return openai_compat.OpenAISession(self.model, AgentSettings(), "sys", messages or [Message("user", "hi")], tools)

    async def turn(self, session, allow_tools=True):
        return await session.next_turn(allow_tools=allow_tools, on_text=ignore, deadline=Deadline(10))

    async def test_fragmented_tool_calls_and_history(self):
        self.replies = [
            (200, sse(
                delta(reasoning_content="nghĩ "), delta(reasoning_content="tiếp"),
                delta(tool_calls=[fragment(0, "a", "calculate", '{"expres')]),
                delta(tool_calls=[fragment(0, None, None, 'sion": "1+1"}')]),
                delta(tool_calls=[fragment(1, "b", "calculate", "{bad")]),
                delta("tool_calls"),
                {**delta(), "choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3}},
            )),
            (200, sse(delta(content="<think>bí mật</think>\nHai"), delta("length", content=" ạ"))),
        ]
        session = self.session()
        turn = await self.turn(session)
        self.assertEqual([(c.id, c.args) for c in turn.tool_calls], [("a", {"expression": "1+1"}), ("b", None)])
        self.assertEqual(turn.tokens, 3)
        session.add_tool_results([(c, "2") for c in turn.tool_calls])
        turn = await self.turn(session, allow_tools=False)
        self.assertEqual((turn.text, turn.finish), ("Hai ạ", "length"))

        sent = self.requests[1]
        self.assertEqual(sent["tool_choice"], "none")
        self.assertEqual([m["role"] for m in sent["messages"]], ["system", "user", "assistant", "tool", "tool"])
        assistant = sent["messages"][2]
        self.assertEqual(assistant["reasoning_content"], "nghĩ tiếp")
        self.assertEqual(assistant["tool_calls"][1]["function"]["arguments"], "{}")

    async def test_calls_sharing_or_missing_an_index(self):
        for index in (0, None):
            self.replies = [(200, sse(
                delta(tool_calls=[fragment(index, "a", "calculate", '{"expression": "1"}')]),
                delta(tool_calls=[fragment(index, "b", "calculate", '{"expression": "2"}')]),
                delta("tool_calls"),
            ))]
            turn = await self.turn(self.session())
            self.assertEqual([c.args for c in turn.tool_calls], [{"expression": "1"}, {"expression": "2"}])

    async def test_images_are_sent(self):
        self.replies = [(200, sse(delta("stop", content="ok")))]
        await self.turn(self.session([Message("user", "xem", [("image/png", b"abc")])]))
        url = self.requests[0]["messages"][1]["content"][1]["image_url"]["url"]
        self.assertEqual(url, "data:image/png;base64,YWJj")

    async def test_error_classification(self):
        for status, expected in ((400, None), (401, "permanent"), (402, "permanent"), (429, "temporary"), (503, "temporary")):
            self.replies = [(status, b'{"error": {"message": "x"}}')]
            with self.assertRaises(Exception) as caught:
                await self.turn(self.session())
            self.assertEqual(agent.classify_error(caught.exception), expected, status)

    def test_reasoning_details_are_joined(self):
        details = []
        openai_compat._merge_reasoning(details, [{"index": 0, "type": "t", "text": "a"}])
        openai_compat._merge_reasoning(details, [{"index": 0, "type": "t", "text": "b", "signature": "s"}])
        openai_compat._merge_reasoning(details, [{"index": 1, "type": "t", "text": "c"}])
        self.assertEqual([d["text"] for d in details], ["ab", "c"])
        self.assertEqual(details[0]["signature"], "s")


class GeminiTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_call_keeps_signature(self):
        def chunk(parts, finish=None):
            return types.GenerateContentResponse(candidates=[{"content": {"parts": parts}, "finish_reason": finish}])

        scripts = [
            [chunk([{"text": "nghĩ", "thought": True}]),
             chunk([{"function_call": {"name": "calculate", "args": {"expression": "1+1"}}, "thought_signature": b"sig"}], "STOP")],
            [chunk([{"text": "Hai"}], "STOP")],
        ]

        async def generate(**kwargs):
            script = scripts.pop(0)

            async def stream():
                for item in script:
                    yield item

            return stream()

        client = NS(aio=NS(models=NS(generate_content_stream=generate)))
        with patch("plugins.azusa.providers.gemini.get_genai_client", return_value=client):
            session = GeminiSession(
                ModelConfig("g", "g", ProviderConfig("gemini", "gemini")), AgentSettings(), "sys",
                [Message("user", "hi")], [REGISTRY._tools["calculate"].spec],
            )
        turn = await session.next_turn(allow_tools=True, on_text=ignore, deadline=Deadline(5))
        self.assertEqual((turn.text, turn.tool_calls[0].args), ("", {"expression": "1+1"}))
        session.add_tool_results([(turn.tool_calls[0], "2")])
        self.assertEqual(session._contents[1].parts[-1].thought_signature, b"sig")
        self.assertEqual(session._contents[2].parts[0].function_response.name, "calculate")
        turn = await session.next_turn(allow_tools=False, on_text=ignore, deadline=Deadline(5))
        self.assertEqual(turn.text, "Hai")


class FakeSession:
    def __init__(self, script, messages):
        self.script, self.messages, self.allowed = script, messages, []

    async def next_turn(self, *, allow_tools, on_text, deadline):
        self.allowed.append(allow_tools)
        item = self.script.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def add_tool_results(self, results):
        self.results = results


class AgentLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        agent.COOLDOWNS.clear()
        self.w = World()
        self.sessions = []

    async def run_agent(self, *scripts, ctx=None, messages=None, vision=False, **settings):
        provider = ProviderConfig("p", "openai", "http://x")
        models = tuple(
            ModelConfig(f"m{i}", f"m{i}", provider, supports_images=vision) for i in range(len(scripts))
        )
        ctx = ctx or self.w.ctx()
        ctx.config = AgentConfig(models=models, settings=AgentSettings(**settings))
        by_name = dict(zip((m.name for m in models), scripts))

        def create(model, _settings, _system, msgs, _tools):
            self.sessions.append(FakeSession(by_name[model.name], msgs))
            return self.sessions[-1]

        with patch.object(agent, "create_session", create):
            return await agent.run_agent(
                messages=messages or [Message("user", "mute")], build_system=lambda t: "sys",
                registry=REGISTRY, ctx=ctx, ui=agent.AgentUI(ignore, ignore),
            )

    async def test_fallback_after_action_does_not_repeat_it(self):
        ctx = self.w.ctx()
        again = Turn(tool_calls=[mute(USER)])
        result = await self.run_agent(
            [Turn(tool_calls=[mute(USER)]), TimeoutError()], [again, Turn(text="xong")], ctx=ctx
        )
        self.assertEqual((result.text, result.model_name), ("xong", "m1"))
        self.assertEqual(self.w.rest.edit_member.await_count, 1)
        self.assertIn("<agent_handoff>", self.sessions[1].messages[-1].text)
        self.assertEqual(len(ctx.actions), 1)
        self.assertEqual([m.name for m in agent.COOLDOWNS.order(list(ctx.config.models))], ["m1", "m0"])

    async def test_step_limit(self):
        loop = [Turn(tool_calls=[call("calculate", expression=str(i))]) for i in range(2)] + [Turn(text="hết")]
        self.assertEqual((await self.run_agent(loop, max_steps=2)).text, "hết")
        self.assertEqual(self.sessions[0].allowed, [True, True, False])

    async def test_blocked_and_truncated(self):
        with self.assertRaises(ContentBlockedError):
            await self.run_agent([Turn(finish="blocked", reason="SAFETY")])
        self.assertEqual(agent.COOLDOWNS._items, {})
        self.assertIn("bị cắt", (await self.run_agent([Turn(text="a", finish="length")])).text)

    async def test_images_without_vision_model(self):
        await self.run_agent([Turn(text="ok")], messages=[Message("user", "x", [("image/png", b"1")])])
        self.assertEqual(self.sessions[0].messages[0].images, [])
        self.assertIn("<agent_images_unsupported>", self.sessions[0].messages[0].text)

    async def test_deadline(self):
        ctx = self.w.ctx()
        ctx.deadline = Deadline(-1)
        with self.assertRaises(DeadlineExceededError):
            await self.run_agent([Turn(text="x")], ctx=ctx)

    async def test_confirmation_time_is_given_back(self):
        ctx = self.w.ctx()

        async def confirm(_):
            await asyncio.sleep(0.15)
            return "no"

        ctx.confirm = confirm
        before = ctx.deadline._at
        await REGISTRY.call(ctx, call("kick_member", user_id=str(USER)))
        self.assertGreaterEqual(ctx.deadline._at - before, 0.14)


def discord_message(content="", *, author=MOD, type=hikari.MessageType.DEFAULT, mentions=(), reply=None, embeds=()):
    user = member(author)
    ref = NS(id=reply.id, channel_id=CHANNEL) if reply else None
    return NS(
        id=MSG, content=content, author=user, member=user, type=type, attachments=[], embeds=list(embeds),
        user_mentions={m: member(m) for m in mentions}, user_mentions_ids=list(mentions),
        message_reference=ref, referenced_message=reply, guild_id=GUILD, channel_id=CHANNEL, respond=AsyncMock(),
    )


class TriggerTests(unittest.IsolatedAsyncioTestCase):
    def test_strip_mention(self):
        for raw in (f"<@{BOT}> mute nó", f"mute <@!{BOT}> nó", f"mute nó <@{BOT}>"):
            self.assertEqual(azusa.strip_mention(raw, BOT), ("mute nó", True))
        self.assertEqual(azusa.strip_mention(f"a\n<@{BOT}> b", BOT)[0], "a\n b")
        for raw in ("@everyone chào", f"<@&{BOT}> chào", f"<@{USER}> chào"):
            self.assertFalse(azusa.strip_mention(raw, BOT)[1])

    def test_is_triggered(self):
        reply = hikari.MessageType.REPLY
        check = azusa.is_triggered
        self.assertTrue(check(discord_message(), BOT, pinged=True, continues=False))
        self.assertTrue(check(discord_message(type=reply, mentions=[BOT]), BOT, pinged=False, continues=True))
        # reply đã tắt ping; reply vào tin khác của bot; tin hệ thống
        self.assertFalse(check(discord_message(type=reply), BOT, pinged=False, continues=True))
        self.assertFalse(check(discord_message(type=reply, mentions=[BOT]), BOT, pinged=False, continues=False))
        pinned = discord_message(type=hikari.MessageType.CHANNEL_PINNED_MESSAGE)
        self.assertFalse(check(pinned, BOT, pinged=True, continues=False))

    def test_is_command(self):
        client = PrefixClient(None, prefix="azu")
        client.add_command(NS(name="ai", aliases=()))
        self.assertTrue(client.is_command(f"azuai <@{BOT}>"))
        self.assertFalse(client.is_command("azu ơi"))
        self.assertFalse(client.is_command(f"<@{BOT}> azuai"))

    def test_prompt_identifies_people(self):
        target = discord_message("chửi bậy", author=USER)
        prompt = azusa.build_prompt(PROMPTS, "mute thằng này", discord_message(mentions=[BOT, OTHER]), BOT, target)
        self.assertIn(f"của: user4 (ID {USER})", prompt)
        self.assertIn(f"Được nhắc trong tin: user5 (ID {OTHER})", prompt)
        self.assertNotIn(f"Được nhắc trong tin: user2", prompt)
        self.assertIn("chửi bậy", prompt)

    def test_untrusted_sources(self):
        get = azusa.initial_untrusted
        self.assertEqual(get(MOD, None, None, False), set())
        self.assertEqual(get(MOD, None, discord_message(author=MOD), False), set())
        self.assertEqual(get(MOD, None, discord_message(author=USER), True), {"reply", "image"})
        mine = memory.Conversation([Message("user", "a", [], MOD), Message("assistant", "b")])
        self.assertEqual(get(MOD, mine, None, False), set())
        self.assertEqual(get(USER, mine, None, False), {"history"})

    async def test_end_to_end_reply_mute_and_memory(self):
        """Ping -> mute the replied author -> continue the conversation by replying to the answer."""
        w = World()
        azusa.MEMORY = memory.Memory()
        app = NS(rest=w.rest, get_me=lambda: NS(id=BOT), cache=MagicMock())
        app.cache.get_guild.return_value = w.guild
        app.cache.get_guild_channel.return_value = NS(name="chung")
        container = MagicMock()
        container.has.return_value = False
        prefix = PrefixClient(app, prefix="azu")
        state = NS(container=container, miru=MagicMock(), prefix=prefix)
        answer = NS(id=MSG + 5)
        answer.edit = AsyncMock(return_value=answer)
        config = AgentConfig(models=(ModelConfig("m", "m", ProviderConfig("p", "openai", "http://x")),))
        sessions = []
        scripts = [[Turn(tool_calls=[mute(USER)]), Turn(text="Em mute rồi")], [Turn(text="Dạ")]]

        def create(model, settings, system, msgs, tools):
            sessions.append(FakeSession(scripts.pop(0), msgs))
            return sessions[-1]

        async def send(message):
            message.respond.return_value = answer
            await azusa.on_message(NS(message=message, is_human=True, app=app))
            return message

        with (
            patch.object(azusa, "get_app_state", return_value=state),
            patch.object(azusa, "get_config", return_value=config),
            patch.object(azusa, "load_prompts", return_value=PROMPTS),
            patch.object(agent, "create_session", create),
        ):
            target = discord_message("spam", author=USER)
            await send(discord_message(f"<@{BOT}> mute thằng này", type=hikari.MessageType.REPLY, reply=target))
            self.assertEqual(w.rest.edit_member.await_args.args, (GUILD, USER))
            embed = answer.edit.await_args.kwargs["embed"]
            self.assertEqual(embed.description, "Em mute rồi")
            self.assertIn("✅ Mute", embed.fields[0].value)

            follow = discord_message("cảm ơn", type=hikari.MessageType.REPLY, reply=answer, mentions=[BOT])
            await send(follow)
            self.assertEqual([m.role for m in sessions[1].messages], ["user", "assistant", "user"])

            ignored = await send(discord_message("chào cả nhà"))
            ignored.respond.assert_not_awaited()
            usage = await send(discord_message(f"<@{BOT}>"))
            self.assertEqual(usage.respond.await_args.args[0], azusa._USAGE)
        self.assertEqual(len(sessions), 2)
        self.assertEqual(azusa._active_users, set())


class WebSearchTests(unittest.IsolatedAsyncioTestCase):
    async def search(self, *replies):
        generate = AsyncMock(side_effect=replies)
        ctx = World().ctx()
        ctx.config = AgentConfig(search_models=tuple(f"s{i}" for i in range(len(replies))))
        client = NS(aio=NS(models=NS(generate_content=generate)))
        with (
            patch("plugins.azusa.tools.utility.get_genai_client", return_value=client),
            patch.dict(os.environ, {"TAVILY_API_KEY": ""}),
        ):
            return ctx, await REGISTRY.call(ctx, call("web_search", query="q"))

    async def test_falls_back_and_collects_sources(self):
        web = NS(title="t", uri="https://e.com")
        good = NS(text="kết quả", candidates=[NS(grounding_metadata=NS(grounding_chunks=[NS(web=web)]))])
        ctx, result = await self.search(RuntimeError("429"), good)
        self.assertEqual((result, ctx.sources), ("kết quả", [("t", "https://e.com")]))
        self.assertIn("web_search", ctx.untrusted)
        _, result = await self.search(NS(text="đoán", candidates=[NS(grounding_metadata=None)]))
        self.assertIn("<web_search_unverified>", result)
        _, result = await self.search(RuntimeError("429"))
        self.assertIn("không tra web được", result)


class TavilyTests(unittest.IsolatedAsyncioTestCase):
    """Runs against a local HTTP server standing in for api.tavily.com."""

    async def search(self, status, body, google=None):
        self.requests = []

        async def handle(reader, writer):
            head = (await reader.readuntil(b"\r\n\r\n")).decode()
            length = next(int(l.split(":")[1]) for l in head.splitlines() if l.lower().startswith("content-length"))
            self.requests.append((head, json.loads(await reader.readexactly(length))))
            data = json.dumps(body).encode()
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
                "Connection: close\r\n\r\n".encode() + data
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        url = f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/search"
        client = NS(aio=NS(models=NS(generate_content=AsyncMock(return_value=google))))
        ctx = World().ctx()
        ctx.config = AgentConfig(search_models=("g",) if google else ())
        async with aiohttp.ClientSession() as ctx.http:
            with (
                patch("plugins.azusa.tools.utility._TAVILY_URL", url),
                patch("plugins.azusa.tools.utility.get_genai_client", return_value=client),
                patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-test"}),
            ):
                result = await REGISTRY.call(ctx, call("web_search", query="q", topic="news"))
        server.close()
        return ctx, result

    async def test_results_and_request(self):
        items = [{"title": f"T{i}", "url": f"https://e.com/{i}", "content": "nội dung " * 400,
                  "published_date": "Tue, 22 Dec 2026"} for i in range(5)]
        ctx, result = await self.search(200, {"results": items})
        head, sent = self.requests[0]
        self.assertIn("Bearer tvly-test", head)
        self.assertEqual((sent["query"], sent["topic"], sent["search_depth"]), ("q", "news", "basic"))
        self.assertIn("https://e.com/4", result)  # đủ 5 kết quả, không bị cắt mất
        self.assertIn("22 Dec 2026", result)
        self.assertEqual(ctx.sources[0], ("T0", "https://e.com/0"))
        self.assertIn("web_search", ctx.untrusted)

    async def test_falls_back_to_google(self):
        web = NS(title="g", uri="https://g.com")
        google = NS(text="từ google", candidates=[NS(grounding_metadata=NS(grounding_chunks=[NS(web=web)]))])
        for status, body in ((432, {"detail": "hết credit"}), (200, {"results": []})):
            ctx, result = await self.search(status, body, google)
            self.assertEqual((result, ctx.sources), ("từ google", [("g", "https://g.com")]))

    async def test_error_does_not_leak_the_key(self):
        with self.assertLogs("azunyan.azusa", "WARNING") as logs:
            _, result = await self.search(401, {"detail": "bad key"})
        self.assertIn("không tra web được", result)
        self.assertNotIn("tvly-test", "".join(logs.output) + result)


class MemoryTests(unittest.TestCase):
    def test_expiry_trim_and_images(self):
        store = memory.Memory()
        messages = [Message("user" if i % 2 == 0 else "assistant", str(i)) for i in range(101)]
        messages[-1].images = [("image/png", b"x")]
        store.save(1, messages, set(), 1)
        kept = store.get(1).messages
        self.assertLessEqual(len(kept), memory.MAX_MESSAGES)
        self.assertEqual((kept[0].role, kept[-1].images), ("user", []))
        store.save(2, messages, set(), 0)
        self.assertIsNone(store.get(2))
        for i in range(memory.MAX_CONVERSATIONS + 5):
            store.save(1000 + i, messages[:1], set(), 1)
        self.assertEqual(len(store._items), memory.MAX_CONVERSATIONS)


class ConfirmViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_the_invoker_can_confirm(self):
        view = views.ConfirmView("Kick X", MOD, 60)
        view.stop = MagicMock()
        stranger = NS(user=NS(id=USER), respond=AsyncMock(), edit_response=AsyncMock())
        self.assertFalse(await view.view_check(stranger))
        owner = NS(user=NS(id=MOD), respond=AsyncMock(), edit_response=AsyncMock())
        self.assertTrue(await view.view_check(owner))
        await view._finish(owner, "no")
        await view._finish(owner, "yes")  # bấm lần hai không đổi kết quả
        self.assertEqual(view.answer, "no")

    async def test_timeout_means_no(self):
        prompt = NS(edit=AsyncMock())
        message = NS(author=NS(id=MOD), respond=AsyncMock(return_value=prompt))
        with patch.object(views.ConfirmView, "wait", AsyncMock()):
            answer = await views.Responder(message, MagicMock()).confirm("Kick X", 1)
        self.assertEqual(answer, "timeout")
        self.assertEqual(prompt.edit.await_args.kwargs["components"], [])
