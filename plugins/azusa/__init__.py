"""plugins/azusa/__init__.py — AI agent, triggered only by pinging the bot (no commands)"""
from __future__ import annotations

import logging
import re

import hikari

import core.prefix as lightbulb
from core.prompts import PromptError, Prompts, load_prompts
from core.state import AppState, get_app_state
from plugins.ai.core import AIUserError, collect_image_urls, download_images
from plugins.azusa.agent import AgentUI, run_agent
from plugins.azusa.config import get_config
from plugins.azusa.memory import Conversation, Memory
from plugins.azusa.providers.base import Deadline, Message
from plugins.azusa.providers.openai_compat import close_clients
from plugins.azusa.tools import REGISTRY
from plugins.azusa.tools.registry import SOURCE_REPLY, ToolContext
from plugins.azusa.tools.server import one_line
from plugins.azusa.views import Responder
from plugins.note.service import NoteService

log = logging.getLogger("azunyan.azusa")

_MAX_REPLY_LEN = 4000
_USAGE = "Senpai cần gì ạ? Ping em kèm yêu cầu, hoặc reply một tin nhắn rồi ping em."

MEMORY = Memory()
_active_users: set[int] = set()


def strip_mention(content: str, bot_id: int) -> tuple[str, bool]:
    """Remove pings of the bot. Returns (text, whether the bot was pinged in the text)."""
    text, count = re.subn(rf"<@!?{bot_id}>", " ", content)
    return re.sub(r"[ \t]{2,}", " ", text).strip(), count > 0


def is_triggered(message: hikari.Message, bot_id: int, *, pinged: bool, continues: bool) -> bool:
    """An explicit ping, or a reply (with its ping left on) to a remembered agent answer."""
    if message.type not in (hikari.MessageType.DEFAULT, hikari.MessageType.REPLY):
        return False
    return pinged or (continues and bot_id in (message.user_mentions_ids or ()))


async def _get_referenced(message: hikari.Message, app: hikari.RESTAware) -> hikari.PartialMessage | None:
    if message.type != hikari.MessageType.REPLY:
        return None
    if message.referenced_message is not None:
        return message.referenced_message
    ref = message.message_reference
    if ref is None or ref.id is None:
        return None
    try:
        return await app.rest.fetch_message(ref.channel_id, ref.id)
    except hikari.HikariError as exc:
        log.debug("Could not fetch referenced message: %r", exc)
        return None


def _user_line(user: hikari.User) -> str:
    name = getattr(user, "display_name", None) or user.global_name or user.username
    return f"{one_line(name)} (ID {user.id})"


def build_prompt(
    prompts: Prompts,
    text: str,
    message: hikari.Message,
    bot_id: int,
    referenced: hikari.PartialMessage | None,
) -> str:
    """Put IDs known from Discord next to the request so the model never has to guess them."""
    lines = [f"Người ra lệnh: {_user_line(message.member or message.author)}"]
    mentions = [u for u in (message.user_mentions or {}).values() if u.id != bot_id]
    lines += [f"Được nhắc trong tin: {_user_line(user)}" for user in mentions]
    if referenced is not None and referenced.author:
        whose = "chính em (bot)" if referenced.author.id == bot_id else _user_line(referenced.author)
        lines.append(f"Đang reply tin nhắn {referenced.id} của: {whose}")

    blocks = [prompts.render("agent_context", context="\n".join(lines))]
    if referenced is not None:
        quoted = referenced.content or "\n\n".join(e.description for e in referenced.embeds or () if e.description)
        if quoted:
            blocks.append(prompts.render("agent_reply_context", content=quoted[:_MAX_REPLY_LEN]))
    blocks.append(prompts.render("agent_request", request=text or prompts.render("agent_empty_request")))
    return "\n\n".join(blocks)


def initial_untrusted(
    invoker_id: int,
    conversation: Conversation | None,
    referenced: hikari.PartialMessage | None,
    has_images: bool,
) -> set[str]:
    """Which content in this request was not written by the person giving the order."""
    sources: set[str] = set()
    if conversation is not None:
        sources |= conversation.untrusted
        if any(m.role == "user" and m.author_id != invoker_id for m in conversation.messages):
            sources.add("history")
    elif referenced is not None and (not referenced.author or referenced.author.id != invoker_id):
        sources.add(SOURCE_REPLY)
    if has_images:
        sources.add("image")
    return sources


lb_loader = lightbulb.Loader()


@lb_loader.listener(hikari.StoppingEvent)
async def on_stopping(_: hikari.StoppingEvent) -> None:
    await close_clients()


@lb_loader.listener(hikari.MessageCreateEvent)
async def on_message(event: hikari.MessageCreateEvent) -> None:
    message = event.message
    if not event.is_human:
        return
    bot = event.app.get_me()  # type: ignore[attr-defined]
    if bot is None:
        return

    text, pinged = strip_mention(message.content or "", bot.id)
    reference_id = message.message_reference.id if message.message_reference else None
    conversation = MEMORY.get(reference_id) if reference_id else None
    if not is_triggered(message, bot.id, pinged=pinged, continues=conversation is not None):
        return

    state = get_app_state(event.app)
    if state.container is None or state.prefix.is_command(message.content or ""):
        return

    author_id = message.author.id
    responder = Responder(message, state.miru)
    if author_id in _active_users:
        await responder.error("Yêu cầu trước của bạn vẫn đang được xử lý, đợi xong rồi thử lại.", [])
        return
    _active_users.add(author_id)
    try:
        await _handle(state, message, bot.id, text, conversation, responder)
    finally:
        _active_users.discard(author_id)


async def _handle(
    state: AppState,
    message: hikari.Message,
    bot_id: int,
    text: str,
    conversation: Conversation | None,
    responder: Responder,
) -> None:
    assert state.container is not None
    app = state.prefix.app
    ctx: ToolContext | None = None
    try:
        referenced = None if conversation else await _get_referenced(message, app)
        image_urls = await collect_image_urls(
            text, attachments=list(message.attachments), referenced_message=referenced
        )
        if not text and not image_urls and referenced is None:
            await message.respond(_USAGE, reply=True, reply_must_exist=False)
            return

        prompts = load_prompts()
        config = get_config()
        settings = config.settings
        deadline = Deadline(settings.total_timeout_seconds)
        await responder.status("✦ Đang suy nghĩ...")
        parts = await download_images(image_urls)
        images = [(p.inline_data.mime_type, p.inline_data.data) for p in parts if p.inline_data]

        prompt = build_prompt(prompts, text, message, bot_id, referenced)
        if len(images) < len(image_urls):
            failed = len(image_urls) - len(images)
            prompt += "\n\n" + prompts.render("agent_images_failed", failed=failed, total=len(image_urls))
        user_message = Message("user", prompt, images, message.author.id)
        history = [*(conversation.messages if conversation else []), user_message]

        guild = app.cache.get_guild(message.guild_id) if message.guild_id else None
        channel = app.cache.get_guild_channel(message.channel_id) or app.cache.get_thread(message.channel_id)
        replied_author = referenced.author.id if referenced is not None and referenced.author else None
        ctx = ToolContext(
            app=app,
            config=config,
            prompts=prompts,
            http=state.container.http,
            message=message,
            invoker=message.author,
            guild=guild,
            confirm=lambda summary: responder.confirm(summary, settings.confirm_timeout_seconds),
            deadline=deadline,
            note_service=state.container.resolve(NoteService) if state.container.has(NoteService) else None,
            replied_author_id=replied_author,
            untrusted=initial_untrusted(message.author.id, conversation, referenced, bool(image_urls)),
        )
        author_name = one_line((message.member or message.author).display_name or message.author.username)

        result = await run_agent(
            messages=history,
            build_system=lambda has_tools: prompts.system(
                "agent_rules" if has_tools else "agent_no_tools",
                username=author_name,
                server_name=guild.name if guild else "DM",
                channel_name=(channel.name if channel else None) or "DM",
            ),
            registry=REGISTRY,
            ctx=ctx,
            ui=AgentUI(text=responder.stream, status=responder.status),
        )
        sent = await responder.final(result, ctx.sources, ctx.actions)

        answer = result.text
        if ctx.actions:
            answer += "\n\n" + prompts.render("agent_action_log", actions="\n".join(ctx.actions))
        MEMORY.save(sent.id, [*history, Message("assistant", answer)], ctx.untrusted, settings.memory_hours)
    except (AIUserError, PromptError) as exc:
        log.warning("Agent request failed: %s (cause: %r)", exc, exc.__cause__)
        await responder.error(str(exc), ctx.actions if ctx else [])
    except Exception:
        log.exception("Agent error")
        await responder.error("Có lỗi xảy ra khi xử lý, vui lòng thử lại sau.", ctx.actions if ctx else [])
