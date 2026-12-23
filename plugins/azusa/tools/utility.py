"""plugins/azusa/tools/utility.py — Web search and wrappers around existing plugins"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from functools import partial
from typing import Any

import aiohttp
from google.genai import types

from plugins.ai.core import get_genai_client
from plugins.azusa.tools.registry import ActionPlan, Tool, ToolContext, ToolError
from plugins.calculate.core import format_result as calculate_result
from plugins.dictionary.core import lookup_word
from plugins.kanji.core import kanji_parsed
from plugins.note.service import NoteError
from plugins.song.core import format_result as format_song
from plugins.song.core import search_songs

log = logging.getLogger("azunyan.azusa")

_TAVILY_URL = "https://api.tavily.com/search"
_TAVILY_TIMEOUT = 15.0
_TAVILY_CONTENT_LEN = 1000
_GOOGLE_TIMEOUT = 40.0


async def _calculate(ctx: ToolContext, args: dict[str, Any]) -> str:
    return calculate_result(args["expression"], 6)


async def _dictionary(ctx: ToolContext, args: dict[str, Any]) -> str:
    return await lookup_word(ctx.http, args["word"]) or "Không tìm thấy từ này."


async def _kanji(ctx: ToolContext, args: dict[str, Any]) -> str:
    result = await kanji_parsed(ctx.http, args["kanji"])
    return result if isinstance(result, str) else json.dumps(result, ensure_ascii=False)


async def _songs(ctx: ToolContext, args: dict[str, Any]) -> str:
    songs = await search_songs(ctx.http, args["query"], args.get("search_by", "song"))
    if not songs:
        return "Không tìm thấy bài hát nào."
    lines = []
    for song in songs[:10]:
        item = format_song(song)
        lines.append(f"- {item['song']} | {item['artist']} | {item['anime']} | {song.get('songType') or ''}")
    return "\n".join(lines)


async def _get_note(ctx: ToolContext, args: dict[str, Any]) -> str:
    if ctx.note_service is None:
        raise ToolError("Ghi chú hiện không dùng được.")
    try:
        return await ctx.note_service.get(args["key"])
    except NoteError:
        return "Không có ghi chú với key này."


async def _save_note(ctx: ToolContext, args: dict[str, Any]) -> ActionPlan:
    if ctx.note_service is None:
        raise ToolError("Ghi chú hiện không dùng được.")

    async def execute() -> None:
        try:
            await ctx.note_service.save(args["key"], args["text"])
        except NoteError:
            raise ToolError("key đã tồn tại") from None

    return ActionPlan(f"Lưu ghi chú `{args['key'][:80]}`", execute)


async def _search_tavily(ctx: ToolContext, query: str, topic: str) -> str | None:
    """Search with Tavily (1 credit per call). Returns None when it is not configured or found nothing."""
    api_key = os.getenv("TAVILY_API_KEY", "").strip()
    if not api_key:
        return None
    async with ctx.http.post(
        _TAVILY_URL,
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "query": query,
            "topic": topic,
            "search_depth": "basic",
            "max_results": 5,
            "include_published_date": True,
        },
        timeout=aiohttp.ClientTimeout(total=max(1.0, min(_TAVILY_TIMEOUT, ctx.deadline.remaining))),
    ) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}: {(await response.text())[:200]}")
        results = (await response.json()).get("results") or []

    blocks = []
    for item in results:
        ctx.sources.append((item.get("title"), item.get("url")))
        date = f" ({item['published_date']})" if item.get("published_date") else ""
        content = " ".join((item.get("content") or "").split())[:_TAVILY_CONTENT_LEN]
        blocks.append(f"- {item.get('title')}{date}\n  {item.get('url')}\n  {content}")
    return "\n".join(blocks) or None


async def _search_google(ctx: ToolContext, query: str, model: str) -> str | None:
    """Ask a Google model that has built-in search."""
    response = await asyncio.wait_for(
        get_genai_client().aio.models.generate_content(
            model=model,
            contents=query,
            config=types.GenerateContentConfig(
                system_instruction=ctx.prompts.render("web_search_system"),
                tools=[types.Tool(google_search=types.GoogleSearch())],
            ),
        ),
        timeout=min(_GOOGLE_TIMEOUT, ctx.deadline.remaining),
    )
    if not response.text:
        return None
    metadata = response.candidates[0].grounding_metadata if response.candidates else None
    found = [c.web for c in (metadata.grounding_chunks if metadata else None) or [] if c.web and c.web.uri]
    ctx.sources.extend((web.title, web.uri) for web in found)
    # Không có nguồn nghĩa là model tự trả lời mà không tra web
    return response.text if found else f"{response.text}\n{ctx.prompts.render('web_search_unverified')}"


async def _web_search(ctx: ToolContext, args: dict[str, Any]) -> str:
    query = args["query"]
    attempts = [("tavily", partial(_search_tavily, ctx, query, args.get("topic", "general")))]
    attempts += [(model, partial(_search_google, ctx, query, model)) for model in ctx.config.search_models]
    for name, search in attempts:
        if ctx.deadline.expired:
            break
        try:
            if result := await search():
                return result
        except Exception as exc:
            log.warning("web_search with %s failed: %s: %s", name, type(exc).__name__, str(exc)[:200])
    raise ToolError("Hiện không tra web được. Nói rõ điều này, không bịa thông tin.")


TOOLS = [
    Tool(
        "web_search",
        "Tra cứu web. Dùng cho tin tức, dữ liệu mới hoặc khi không chắc chắn.",
        {
            "query": {"type": "string", "maxLength": 400, "description": "Câu cần tra cứu, ngắn gọn"},
            "topic": {"type": "string", "enum": ["general", "news"], "description": "news cho tin tức mới"},
        },
        ("query",),
        run=_web_search,
    ),
    Tool(
        "calculate",
        "Tính biểu thức số học. Hỗ trợ + - * / % **, sqrt, log, sin/cos/tan (radian), sind/cosd/tand (độ), pi.",
        {"expression": {"type": "string"}},
        ("expression",),
        run=_calculate,
        untrusted_output=False,
    ),
    Tool(
        "lookup_english_word",
        "Tra định nghĩa một từ tiếng Anh.",
        {"word": {"type": "string"}},
        ("word",),
        run=_dictionary,
    ),
    Tool(
        "lookup_kanji",
        "Tra nghĩa, âm Hán Việt, on/kun của một chữ Kanji.",
        {"kanji": {"type": "string", "maxLength": 10}},
        ("kanji",),
        run=_kanji,
    ),
    Tool(
        "search_anime_songs",
        "Tìm bài hát anime (opening, ending, insert).",
        {
            "query": {"type": "string"},
            "search_by": {"type": "string", "enum": ["song", "anime", "artist"], "description": "Mặc định: song"},
        },
        ("query",),
        run=_songs,
    ),
    Tool(
        "get_note",
        "Lấy ghi chú đã lưu theo key.",
        {"key": {"type": "string"}},
        ("key",),
        run=_get_note,
    ),
    Tool(
        "save_note",
        "Lưu ghi chú mới. Chỉ dùng khi người dùng yêu cầu lưu. Ghi chú dùng chung cho mọi người.",
        {"key": {"type": "string", "maxLength": 100}, "text": {"type": "string", "maxLength": 1900}},
        ("key", "text"),
        prepare=_save_note,
    ),
]
