"""core/prompts.py — Prompt files with hot reload

Prompts are not tracked in git. Each *.md in the prompts folder is one prompt named after
the file; snippets.yaml holds the short ones. Data is filled in at $name.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from string import Template

import yaml

from core.config import settings

log = logging.getLogger("azunyan.prompts")

SYSTEM_VARIABLES = frozenset({"username", "server_name", "channel_name", "current_time"})

# Mọi prompt code cần, kèm các biến bắt buộc phải có trong đó
REQUIRED: dict[str, frozenset[str]] = {
    # *.md
    "system": frozenset(),  # được dùng SYSTEM_VARIABLES, không bắt buộc
    "search": frozenset(),
    "no_search": frozenset(),
    "agent_rules": frozenset(),
    "agent_no_tools": frozenset(),
    # snippets.yaml
    "ai_empty_request": frozenset(),
    "ai_images_missing": frozenset({"missing", "total"}),
    "ai_reply_context": frozenset({"author", "content"}),
    "ai_request": frozenset({"request"}),
    "agent_context": frozenset({"context"}),
    "agent_reply_context": frozenset({"content"}),
    "agent_request": frozenset({"request"}),
    "agent_empty_request": frozenset(),
    "agent_images_failed": frozenset({"failed", "total"}),
    "agent_images_unsupported": frozenset(),
    "agent_handoff": frozenset({"journal"}),
    "agent_action_log": frozenset({"actions"}),
    "web_search_system": frozenset(),
    "web_search_unverified": frozenset(),
}


class PromptError(RuntimeError):
    """Prompts are missing or broken. The message is safe to show; details are logged."""

    def __init__(self) -> None:
        super().__init__("Bot chưa được cài đủ prompt, xem log để biết chi tiết.")


class Prompts:
    """An immutable, checked snapshot: a hot reload never changes a request already running."""

    def __init__(self, texts: dict[str, str]) -> None:
        problems: dict[str, str] = {}
        for key, variables in REQUIRED.items():
            text = texts.get(key, "")
            if not text.strip():
                problems[key] = "missing"
            elif lacking := variables - set(Template(text).get_identifiers()):
                problems[key] = f"lacks {', '.join('$' + name for name in sorted(lacking))}"
        if problems:
            log.error("Invalid prompts in %s: %s", settings.prompts_dir, problems)
            raise PromptError
        self._templates = {key: Template(texts[key].strip()) for key in REQUIRED}

    def render(self, key: str, **values: object) -> str:
        # safe_substitute: dấu $ lạc trong prompt được giữ nguyên thay vì gây lỗi
        return self._templates[key].safe_substitute(values)

    def system(self, *extra: str, username: str, server_name: str, channel_name: str) -> str:
        """The persona prompt followed by the given extra sections."""
        now = datetime.now(timezone(timedelta(hours=7)))
        persona = self.render(
            "system",
            username=username,
            server_name=server_name,
            channel_name=channel_name,
            current_time=f"{now:%Y-%m-%d %H:%M:%S}",
        )
        return "\n\n".join([persona, *(self.render(key) for key in extra)])


def _read_dir(directory: Path) -> dict[str, str]:
    texts = {path.stem: path.read_text(encoding="utf-8") for path in sorted(directory.glob("*.md"))}
    snippets = directory / "snippets.yaml"
    if snippets.is_file():
        loaded = yaml.safe_load(snippets.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, dict):
            raise ValueError("snippets.yaml must be a mapping")
        texts.update({str(key): value for key, value in loaded.items() if isinstance(value, str)})
    return texts


def _signature(directory: Path) -> tuple[tuple[str, int], ...]:
    return tuple(
        (path.name, path.stat().st_mtime_ns)
        for path in sorted(directory.iterdir())
        if path.suffix in (".md", ".yaml")
    )


_cache: Prompts | None = None
_cache_signature: object = None


def load_prompts() -> Prompts:
    """Return the current prompts, or the last valid ones if the files are broken."""
    global _cache, _cache_signature
    directory = Path(settings.prompts_dir)
    try:
        signature = _signature(directory)
        if _cache is None or signature != _cache_signature:
            _cache = Prompts(_read_dir(directory))
            _cache_signature = signature
            log.info("Loaded prompts from %s", directory)
    except Exception as exc:
        if not isinstance(exc, PromptError):
            log.error("Cannot read prompts from %s: %s", directory, exc)
        if _cache is None:
            raise PromptError from exc
    return _cache
