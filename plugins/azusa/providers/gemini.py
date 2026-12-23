"""plugins/azusa/providers/gemini.py — Google Gemini backend"""
from __future__ import annotations

from contextlib import aclosing
from typing import Any

from google.genai import types

from plugins.ai.core import get_genai_client
from plugins.azusa.config import AgentSettings, ModelConfig
from plugins.azusa.providers.base import (
    ContentBlockedError,
    Deadline,
    DeadlineExceededError,
    Message,
    TextCallback,
    ToolCall,
    ToolSpec,
    Turn,
    timed_stream,
)

_BLOCKED = frozenset({"SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"})


def _name(value: Any) -> str:
    return str(getattr(value, "name", value))


class GeminiSession:
    def __init__(
        self,
        model: ModelConfig,
        settings: AgentSettings,
        system: str,
        messages: list[Message],
        tools: list[ToolSpec],
    ) -> None:
        self._client = get_genai_client()
        self._model = model
        self._settings = settings
        self._system = system
        self._tools = tools
        self._contents = [
            types.Content(
                role="model" if m.role == "assistant" else "user",
                parts=[
                    types.Part.from_text(text=m.text),
                    *(types.Part.from_bytes(data=data, mime_type=mime) for mime, data in m.images),
                ],
            )
            for m in messages
        ]

    def _config(self, allow_tools: bool) -> types.GenerateContentConfig:
        config = types.GenerateContentConfig(
            system_instruction=self._system,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
        )
        if self._model.thinking_level is not None:
            config.thinking_config = types.ThinkingConfig(thinking_level=self._model.thinking_level)
        elif self._model.thinking_budget is not None:
            config.thinking_config = types.ThinkingConfig(thinking_budget=self._model.thinking_budget)
        if self._tools:
            config.tools = [
                types.Tool(
                    function_declarations=[
                        types.FunctionDeclaration(
                            name=t.name, description=t.description, parameters_json_schema=t.parameters
                        )
                        for t in self._tools
                    ]
                )
            ]
            if not allow_tools:
                config.tool_config = types.ToolConfig(
                    function_calling_config=types.FunctionCallingConfig(mode="NONE")
                )
        return config

    async def next_turn(self, *, allow_tools: bool, on_text: TextCallback, deadline: Deadline) -> Turn:
        turn = Turn()
        parts: list[types.Part] = []
        stream = timed_stream(
            self._client.aio.models.generate_content_stream(
                model=self._model.model, contents=self._contents, config=self._config(allow_tools)
            ),
            self._settings,
            deadline,
        )
        try:
            async with aclosing(stream):
                async for chunk in stream:
                    if chunk.prompt_feedback and chunk.prompt_feedback.block_reason:
                        raise ContentBlockedError(_name(chunk.prompt_feedback.block_reason))
                    if chunk.usage_metadata and chunk.usage_metadata.total_token_count:
                        turn.tokens = chunk.usage_metadata.total_token_count
                    if not chunk.candidates:
                        continue
                    candidate = chunk.candidates[0]
                    if candidate.finish_reason is not None:
                        turn.reason = _name(candidate.finish_reason)
                    for part in (candidate.content.parts if candidate.content else None) or []:
                        parts.append(part)
                        if part.function_call:
                            call = part.function_call
                            turn.tool_calls.append(ToolCall(call.id or "", call.name or "", dict(call.args or {})))
                        elif part.text and not part.thought:
                            turn.text += part.text
                            await on_text(turn.text)
        except DeadlineExceededError:
            if not turn.text.strip():
                raise
            turn.finish = "deadline"
            turn.tool_calls.clear()
            return turn

        if turn.reason == "MAX_TOKENS":
            turn.finish = "length"
        elif turn.reason in _BLOCKED:
            turn.finish = "blocked"
        # Gửi lại nguyên vẹn các part vì thought_signature là bắt buộc khi gọi tool
        self._contents.append(types.Content(role="model", parts=parts))
        return turn

    def add_tool_results(self, results: list[tuple[ToolCall, str]]) -> None:
        self._contents.append(
            types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=call.id or None, name=call.name, response={"result": result}
                        )
                    )
                    for call, result in results
                ],
            )
        )
