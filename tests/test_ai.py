"""Offline tests for plugins/ai. Run: python -m unittest discover tests"""
from __future__ import annotations

import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import aiohttp
from google.genai import types

import plugins.ai as ai
from plugins.ai import core, views
from tests.fakes import PROMPTS

CONFIG = core.AIConfig(models=(core.ModelConfig("a", "a"), core.ModelConfig("b", "b")))


def text_chunk(text: str | None, finish: str | None = None) -> types.GenerateContentResponse:
    parts = [{"text": text}] if text else []
    return types.GenerateContentResponse(
        candidates=[{"content": {"parts": parts}, "finish_reason": finish}]
    )


class FakeClient:
    """Replays one script per model call; an Exception is raised, a float is slept."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.calls = []
        self.aio = NS(models=self)

    async def generate_content_stream(self, **kwargs):
        self.calls.append(kwargs)
        script = self.scripts.pop(0)

        async def stream():
            for item in script:
                if isinstance(item, Exception):
                    raise item
                if isinstance(item, float):
                    await asyncio.sleep(item)
                    continue
                yield item

        return stream()


class ParsingTests(unittest.TestCase):
    def test_malformed_url_is_ignored(self):
        self.assertEqual(
            core.detect_image_url("http://[abc/x.png https://e.com/a.png"), ["https://e.com/a.png"]
        )
        self.assertEqual(views.sanitize_sources([("x", "http://[abc/x")]), [])

    def test_tools(self):
        self.assertEqual(core._parse_tools("search", "m"), ("search",))
        self.assertEqual(core._parse_tools(["Search"], "m"), ("search",))
        with self.assertLogs("azunyan.ai", "WARNING"):
            self.assertEqual(core._parse_tools(["serach"], "m"), ())

    def test_repo_config_is_valid(self):
        self.assertTrue(core.get_ai_config().models)

    @patch.object(ai, "load_prompts", return_value=PROMPTS)
    def test_reply_context_uses_embed(self, _):
        author = NS(global_name=None, username="bot")
        ref = NS(content=None, author=author, embeds=[NS(description="câu trả lời cũ")])
        self.assertIn("câu trả lời cũ", ai._attach_reply_context("giải thích thêm", ref))
        ref.content = "nội dung"
        self.assertNotIn("câu trả lời cũ", ai._attach_reply_context("hỏi", ref))


class SplitTextTests(unittest.TestCase):
    def test_no_empty_block_when_cut_before_closing_fence(self):
        pages = views.split_text("```py\n" + "x = 1\n" * 664 + "```\nend " + "word " * 300)
        self.assertEqual(len(pages), 2)
        self.assertTrue(pages[1].startswith("end "))

    def test_pages_are_bounded_and_balanced(self):
        for n in range(600, 720):
            text = "```py\n" + "x = 1\n" * n + "```\n" + "word " * 1500
            for page in views.split_text(text):
                self.assertLessEqual(len(page), views.MAX_EMBED_LEN)
                self.assertIsNone(views.find_open_code_fence(page))

    def test_single_line_fence_is_closed(self):
        self.assertIsNone(views.find_open_code_fence("```a```\nhello"))


class DownloadTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.hits = 0

        async def handle(reader, writer):
            self.hits += 1
            request = await reader.readuntil(b"\r\n\r\n")
            if b"/redirect" in request:
                head = b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/x.png\r\nContent-Length: 0\r\n\r\n"
            elif b"/untyped" in request:
                head = b"HTTP/1.1 200 OK\r\nContent-Length: 3\r\n\r\nabc"
            else:
                head = b"HTTP/1.1 200 OK\r\nContent-Type: image/png\r\nContent-Length: 3\r\n\r\nabc"
            writer.write(head)
            await writer.drain()
            writer.close()

        self.server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]

    async def asyncTearDown(self):
        self.server.close()

    async def test_internal_addresses_are_never_contacted(self):
        for host in ("127.0.0.1", "localhost", "2130706433", "[::ffff:127.0.0.1]"):
            self.assertEqual(await core.download_images([f"http://{host}:{self.port}/a.png"]), [], host)
        self.assertEqual(self.hits, 0)

    def test_public_ip_check(self):
        for ip in ("10.0.0.1", "192.168.1.1", "169.254.169.254", "::1", "fe80::1%eth0", "0.0.0.0"):
            self.assertFalse(core._is_public_ip(ip), ip)
        self.assertTrue(core._is_public_ip("8.8.8.8"))

    async def fetch_as_public(self, path):
        """Pretend "public.test" is public and served by the local server."""
        port = self.port

        class Resolver(aiohttp.ThreadedResolver):
            async def resolve(self, host, port_=0, family=0):
                return [dict(hostname=host, host="127.0.0.1", port=port, family=2, proto=0, flags=0)]

        connector = aiohttp.TCPConnector(resolver=Resolver())
        async with aiohttp.ClientSession(connector=connector) as session:
            return await core._download_single_image(session, f"http://public.test:{port}{path}")

    async def test_image_ok(self):
        part = await self.fetch_as_public("/a.png")
        self.assertEqual(part.inline_data.data, b"abc")

    async def test_redirect_to_internal_and_untyped_are_rejected(self):
        with self.assertLogs("azunyan.ai", "WARNING") as logs:
            self.assertIsNone(await self.fetch_as_public("/redirect"))
        self.assertIn("non-public address", logs.output[0])
        self.assertIsNone(await self.fetch_as_public("/untyped"))


class RequestTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        core.reset_model_cooldowns()
        core._active_users.clear()
        self.out = []

    async def run_request(self, client, *, prompt="hi", urls=(), images=(), config=CONFIG, author_id=0):
        async def edit(embed, components=None):
            self.out.append(embed.description)

        with (
            patch.object(core, "get_genai_client", return_value=client),
            patch.object(core, "get_ai_config", return_value=config),
            patch.object(core, "load_prompts", return_value=PROMPTS),
            patch.object(core, "download_images", AsyncMock(return_value=list(images))),
        ):
            await core.process_ai_request(
                prompt, list(urls), "u", "s", "c", edit_fn=edit, followup_fn=edit, author_id=author_id
            )
        return self.out[-1]

    async def test_blocked_prompt_stops_without_cooldown(self):
        client = FakeClient([types.GenerateContentResponse(prompt_feedback={"block_reason": "SAFETY"})])
        self.assertIn("SAFETY", await self.run_request(client))
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(core._model_cooldowns, {})

    async def test_blocked_output_tries_next_model(self):
        client = FakeClient([text_chunk(None, "SAFETY")], [text_chunk("ok", "STOP")])
        self.assertEqual(await self.run_request(client), "ok")
        self.assertEqual(core._model_cooldowns, {})

    async def test_failure_falls_back_with_cooldown(self):
        client = FakeClient([TimeoutError()], [text_chunk("ok", "STOP")])
        with self.assertLogs("azunyan.ai", "WARNING") as logs:
            self.assertEqual(await self.run_request(client), "ok")
        self.assertIn("TimeoutError", logs.output[0])
        self.assertEqual(list(core._model_cooldowns), ["a"])

    async def test_truncated_answer_is_marked(self):
        final = await self.run_request(FakeClient([text_chunk("```py\nx", "MAX_TOKENS")]))
        self.assertIn("bị cắt", final)
        self.assertIsNone(views.find_open_code_fence(final))

    async def test_deadline(self):
        config = core.AIConfig(CONFIG.models, core.AISettings(total_timeout_seconds=0.1))
        self.assertIn("quá lâu", await self.run_request(FakeClient([5.0]), config=config))
        self.assertEqual(core._model_cooldowns, {})
        final = await self.run_request(FakeClient([text_chunk("một nửa"), 5.0]), config=config)
        self.assertTrue(final.startswith("một nửa"))
        self.assertIn("quá thời gian", final)

    async def test_images_missing(self):
        client = FakeClient()
        self.assertIn("Không tải được ảnh", await self.run_request(client, prompt="", urls=["x"]))
        self.assertEqual(client.calls, [])
        image = types.Part.from_bytes(data=b"x", mime_type="image/png")
        client = FakeClient([text_chunk("ok", "STOP")])
        self.assertIn("1/2 ảnh", await self.run_request(client, urls=["x", "y"], images=[image]))

    async def test_one_request_per_user(self):
        slow = FakeClient([0.1, text_chunk("ok", "STOP")])
        first = asyncio.create_task(self.run_request(slow, author_id=1))
        await asyncio.sleep(0.02)
        self.assertIn("vẫn đang được xử lý", await self.run_request(FakeClient(), author_id=1))
        self.assertEqual(await first, "ok")
        self.assertEqual(core._active_users, set())
