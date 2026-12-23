from __future__ import annotations

from plugins.azusa.tools import moderation, server, utility
from plugins.azusa.tools.registry import Registry

REGISTRY = Registry([*utility.TOOLS, *server.TOOLS, *moderation.TOOLS])
