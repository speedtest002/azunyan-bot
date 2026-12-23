"""plugins/azusa/config.py — agent_models.yaml with hot reload"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

import yaml

from core.config import settings as app_settings

log = logging.getLogger("azunyan.azusa")


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    name: str
    type: str  # "gemini" | "openai"
    base_url: str | None = None
    api_key_env: str | None = None

    @property
    def api_key(self) -> str:
        return os.getenv(self.api_key_env, "") if self.api_key_env else ""


@dataclass(frozen=True, slots=True)
class ModelConfig:
    name: str
    model: str
    provider: ProviderConfig
    supports_tools: bool = True
    supports_images: bool = False
    thinking_level: str | None = None
    thinking_budget: int | None = None
    extra_body: dict[str, Any] | None = None

    @property
    def key(self) -> str:
        return f"{self.provider.name}:{self.model}"


@dataclass(frozen=True, slots=True)
class AgentSettings:
    request_timeout_seconds: float = 45.0
    stream_chunk_timeout_seconds: float = 60.0
    total_timeout_seconds: float = 240.0
    confirm_timeout_seconds: float = 60.0
    cooldown_seconds: float = 60.0
    max_cooldown_seconds: float = 300.0
    max_steps: int = 6
    max_actions: int = 3
    memory_hours: float = 6.0


@dataclass(frozen=True, slots=True)
class AgentConfig:
    models: tuple[ModelConfig, ...] = ()
    settings: AgentSettings = field(default_factory=AgentSettings)
    search_models: tuple[str, ...] = ()
    disabled_tools: frozenset[str] = frozenset()


def _parse_settings(raw: Any) -> AgentSettings:
    if not isinstance(raw, dict):
        return AgentSettings()
    values: dict[str, Any] = {}
    for spec in fields(AgentSettings):
        if spec.name not in raw:
            continue
        try:
            value = type(spec.default)(raw[spec.name])
            if value < 0 or (value == 0 and "cooldown" not in spec.name and spec.name != "max_actions"):
                raise ValueError("must be positive")
            values[spec.name] = value
        except (TypeError, ValueError) as exc:
            log.warning("Invalid settings.%s=%r (%s); using default", spec.name, raw[spec.name], exc)
    return AgentSettings(**values)


def _parse_providers(raw: Any) -> dict[str, ProviderConfig]:
    providers = {"gemini": ProviderConfig("gemini", "gemini")}
    for name, item in (raw or {}).items():
        kind = str((item or {}).get("type", "openai")).lower()
        if kind not in ("gemini", "openai") or (kind == "openai" and not item.get("base_url")):
            log.warning("Skipping invalid provider %r", name)
            continue
        providers[str(name)] = ProviderConfig(
            str(name), kind, item.get("base_url"), item.get("api_key_env")
        )
    return providers


def parse_config(raw: Any) -> AgentConfig:
    if not isinstance(raw, dict):
        raise ValueError("agent_models.yaml must be a mapping")
    providers = _parse_providers(raw.get("providers"))

    models: list[ModelConfig] = []
    for item in raw.get("models") or []:
        if not isinstance(item, dict) or not item.get("model"):
            log.warning("Skipping invalid model entry: %r", item)
            continue
        if item.get("enabled", True) is False:
            continue
        model_id = str(item["model"])
        provider = providers.get(str(item.get("provider", "gemini")))
        if provider is None:
            log.warning("Skipping model %s: unknown provider %r", model_id, item.get("provider"))
            continue
        if provider.type == "openai" and provider.api_key_env and not provider.api_key:
            log.warning("Skipping model %s: %s is not set", model_id, provider.api_key_env)
            continue
        models.append(
            ModelConfig(
                name=str(item.get("name") or model_id),
                model=model_id,
                provider=provider,
                supports_tools=bool(item.get("supports_tools", True)),
                supports_images=bool(item.get("supports_images", False)),
                thinking_level=item.get("thinking_level"),
                thinking_budget=item.get("thinking_budget"),
                extra_body=item.get("extra_body"),
            )
        )
    if not models:
        raise ValueError("no usable models")

    return AgentConfig(
        models=tuple(models),
        settings=_parse_settings(raw.get("settings")),
        search_models=tuple(str(m) for m in raw.get("search_models") or []),
        disabled_tools=frozenset(str(t) for t in raw.get("disabled_tools") or []),
    )


_cache: AgentConfig | None = None
_cache_mtime: int | None = None


def get_config() -> AgentConfig:
    """Load the config, reusing the last valid one when the file is unchanged or broken."""
    global _cache, _cache_mtime
    path = Path(app_settings.agent_models_path)
    try:
        mtime = path.stat().st_mtime_ns
        if _cache is None or mtime != _cache_mtime:
            _cache = parse_config(yaml.safe_load(path.read_text(encoding="utf-8")))
            _cache_mtime = mtime
            log.info("Loaded %s: %s", path, ", ".join(m.name for m in _cache.models))
    except Exception as exc:
        log.warning("Cannot load %s: %s", path, exc)
        if _cache is None:
            return AgentConfig()
    return _cache
