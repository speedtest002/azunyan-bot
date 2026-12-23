"""plugins/azusa/views.py — Discord output: streaming, confirmation buttons, final answer"""
from __future__ import annotations

import logging
import time

import hikari
import miru

from plugins.ai.views import (
    MAX_EMBED_LEN,
    AIPaginationView,
    build_ai_embed,
    build_source_components,
    sanitize_sources,
    split_text,
)
from plugins.azusa.agent import AgentResult

log = logging.getLogger("azunyan.azusa")

_EDIT_INTERVAL = 1.5
_THINKING_COLOR = 0xA855F7
_WARN_COLOR = 0xFEE75C
_ERROR_COLOR = 0xED4245


class ConfirmView(miru.View):
    def __init__(self, summary: str, author_id: int, timeout: float) -> None:
        super().__init__(timeout=timeout)
        self.summary = summary
        self.author_id = author_id
        self.answer = "timeout"
        self._resolved = False

    def embed(self) -> hikari.Embed:
        titles = {"yes": "Đã xác nhận", "no": "Đã huỷ", "timeout": "Hết thời gian xác nhận"}
        title = titles[self.answer] if self._resolved else "Xác nhận hành động"
        return hikari.Embed(title=title, description=self.summary, color=_WARN_COLOR)

    async def view_check(self, ctx: miru.ViewContext) -> bool:
        if ctx.user.id == self.author_id:
            return True
        await ctx.respond("Chỉ người ra lệnh mới bấm được nút này.", flags=hikari.MessageFlag.EPHEMERAL)
        return False

    async def _finish(self, ctx: miru.ViewContext, answer: str) -> None:
        if self._resolved:
            return
        self._resolved = True
        self.answer = answer
        try:
            await ctx.edit_response(embed=self.embed(), components=[])
        finally:
            self.stop()

    @miru.button(label="Xác nhận", style=hikari.ButtonStyle.DANGER)
    async def yes(self, ctx: miru.ViewContext, button: miru.Button) -> None:
        await self._finish(ctx, "yes")

    @miru.button(label="Huỷ", style=hikari.ButtonStyle.SECONDARY)
    async def no(self, ctx: miru.ViewContext, button: miru.Button) -> None:
        await self._finish(ctx, "no")


def add_actions(embed: hikari.Embed, actions: list[str]) -> hikari.Embed:
    """Actions are listed by code, so the model cannot claim something it did not do."""
    if actions:
        embed.add_field("Hành động (hệ thống ghi lại)", "\n".join(actions)[:1024])
    return embed


class Responder:
    """Owns the single reply message that shows progress and then the answer."""

    def __init__(self, message: hikari.Message, miru_client: miru.Client) -> None:
        self._message = message
        self._miru = miru_client
        self._sent: hikari.Message | None = None
        self._last_edit = 0.0

    async def _show(self, embed: hikari.Embed, components: object = None) -> hikari.Message:
        if self._sent is None:
            self._sent = await self._message.respond(
                embed=embed,
                components=components or hikari.UNDEFINED,
                reply=True,
                reply_must_exist=False,
            )
        else:
            self._sent = await self._sent.edit(embed=embed, components=components)
        return self._sent

    async def status(self, text: str) -> None:
        try:
            await self._show(hikari.Embed(description=text, color=_THINKING_COLOR))
        except Exception as exc:
            log.debug("Status update failed: %r", exc)

    async def stream(self, model_name: str, text: str) -> None:
        now = time.monotonic()
        if now - self._last_edit < _EDIT_INTERVAL or not text.strip():
            return
        self._last_edit = now
        try:
            await self._show(build_ai_embed(text, model_name, 0, False))
        except Exception as exc:
            log.debug("Stream update failed: %r", exc)

    async def confirm(self, summary: str, timeout: float) -> str:
        view = ConfirmView(summary, self._message.author.id, timeout)
        prompt = await self._message.respond(
            embed=view.embed(), components=view, reply=True, reply_must_exist=False, mentions_reply=True
        )
        self._miru.start_view(view, bind_to=prompt)
        await view.wait()
        if view.answer == "timeout":
            view._resolved = True
            try:
                await prompt.edit(embed=view.embed(), components=[])
            except hikari.HikariError as exc:
                log.debug("Could not close confirmation: %r", exc)
        return view.answer

    async def error(self, text: str, actions: list[str]) -> None:
        embed = add_actions(hikari.Embed(description=f"**Lỗi:** {text}", color=_ERROR_COLOR), actions)
        try:
            await self._show(embed)
        except Exception:
            try:
                self._sent = None
                await self._show(embed)
            except Exception as exc:
                log.warning("Could not deliver error: %r; actions: %s", exc, actions)

    async def final(
        self,
        result: AgentResult,
        sources: list[tuple[str | None, str | None]],
        actions: list[str],
    ) -> hikari.Message:
        clean = sanitize_sources(sources)
        try:
            return await self._final(result, clean, actions)
        except hikari.BadRequestError as exc:
            if not clean:
                raise
            log.warning("Final answer with source buttons failed (%s); retrying without", exc)
            return await self._final(result, [], actions)

    async def _final(
        self, result: AgentResult, sources: list[tuple[str, str]], actions: list[str]
    ) -> hikari.Message:
        if len(result.text) <= MAX_EMBED_LEN:
            embed = add_actions(build_ai_embed(result.text, result.model_name, result.tokens, True), actions)
            return await self._show(embed, build_source_components(sources) or None)

        view = AIPaginationView(
            split_text(result.text), result.model_name, result.tokens, sources, self._message.author.id
        )
        sent = await self._show(view._build_embed(), view)
        self._miru.start_view(view, bind_to=sent)
        if actions:
            await self._message.respond(embed=add_actions(hikari.Embed(color=_WARN_COLOR), actions))
        return sent
