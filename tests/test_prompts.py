"""Offline tests for core/prompts.py"""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from core import prompts
from plugins.ai import core as ai_core
from tests.fakes import PROMPTS, TEXTS

ROOT = Path(__file__).parents[1]
WHO = dict(username="Yui", server_name="S", channel_name="c")


class PromptTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        for target in (
            patch.object(prompts, "settings", NS(prompts_dir=str(self.dir))),
            patch.object(prompts, "_cache", None),
            patch.object(prompts, "_cache_signature", None),
        ):
            target.start()
            self.addCleanup(target.stop)

    def write(self, name, text, mtime=1):
        (self.dir / name).write_text(text, encoding="utf-8")
        os.utime(self.dir / name, (mtime, mtime))

    def write_all(self):
        for key, text in TEXTS.items():
            self.write(f"{key}.md", text)

    def test_required_matches_the_code(self):
        code = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "plugins").rglob("*.py"))
        used = set(re.findall(r"render\(\s*[\"'](\w+)[\"']", code))
        sections = {"system", "search", "no_search", "agent_rules", "agent_no_tools"}
        self.assertEqual(used | sections, set(prompts.REQUIRED))

    def test_hot_reload(self):
        self.write_all()
        self.write("system.md", "Em chào ${username}-senpai")
        self.assertEqual(prompts.load_prompts().system("search", **WHO), "Em chào Yui-senpai\n\n<search>")
        self.write("system.md", "Bản hai $username", 2)
        self.assertEqual(prompts.load_prompts().system(**WHO), "Bản hai Yui")

    def test_broken_reload_keeps_previous(self):
        self.write_all()
        prompts.load_prompts()
        for name, text in (("snippets.yaml", "a: ["), ("agent_request.md", "quên biến"), ("search.md", " ")):
            self.write(name, text, 2)
            with self.subTest(name), self.assertLogs("azunyan.prompts", "ERROR"):
                self.assertIn("hello", prompts.load_prompts().render("agent_request", request="hello"))

    def test_missing_prompts_are_reported(self):
        with self.assertLogs("azunyan.prompts", "ERROR") as logs, self.assertRaises(prompts.PromptError):
            prompts.load_prompts()
        self.assertIn("agent_rules", logs.output[0])

    def test_stray_symbols_and_user_text(self):
        built = prompts.Prompts({**TEXTS, "system": "Giá $5 {x} $username"})
        self.assertEqual(built.system(**{**WHO, "username": "$server_name"}), "Giá $5 {x} $server_name")

    def test_search_prompt_follows_the_tool(self):
        for has_search, expected in ((True, "<search>"), (False, "<no_search>")):
            with patch.object(ai_core, "load_prompts", return_value=PROMPTS):
                text = ai_core._build_system_prompt(
                    author_name="Yui", server_name="S", channel_name="c", has_search=has_search
                )
            self.assertTrue(text.endswith("\n\n" + expected))
