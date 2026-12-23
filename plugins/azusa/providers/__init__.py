from __future__ import annotations

from plugins.azusa.config import AgentSettings, ModelConfig
from plugins.azusa.providers.base import Message, Session, ToolSpec
from plugins.azusa.providers.gemini import GeminiSession
from plugins.azusa.providers.openai_compat import OpenAISession


def create_session(
    model: ModelConfig,
    settings: AgentSettings,
    system: str,
    messages: list[Message],
    tools: list[ToolSpec],
) -> Session:
    cls = GeminiSession if model.provider.type == "gemini" else OpenAISession
    return cls(model, settings, system, messages, tools)
