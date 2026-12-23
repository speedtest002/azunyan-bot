"""plugins/azusa/memory.py — In-memory conversations, keyed by the bot message that ended them"""
from __future__ import annotations

import time
from collections import OrderedDict
from dataclasses import dataclass, field

from plugins.azusa.providers.base import Message

MAX_CONVERSATIONS = 500
MAX_MESSAGES = 40


@dataclass(slots=True)
class Conversation:
    messages: list[Message]
    untrusted: set[str] = field(default_factory=set)
    expires_at: float = 0.0


class Memory:
    def __init__(self) -> None:
        self._items: OrderedDict[int, Conversation] = OrderedDict()

    def get(self, message_id: int) -> Conversation | None:
        item = self._items.get(message_id)
        if item is None:
            return None
        if item.expires_at <= time.monotonic():
            del self._items[message_id]
            return None
        self._items.move_to_end(message_id)
        return item

    def save(self, message_id: int, messages: list[Message], untrusted: set[str], hours: float) -> None:
        kept = messages[-MAX_MESSAGES:]
        while kept and kept[0].role != "user":
            kept = kept[1:]
        # Không giữ ảnh để tránh tốn RAM
        stored = [
            Message(m.role, m.text + (f"\n[đã gửi kèm {len(m.images)} ảnh]" if m.images else ""), [], m.author_id)
            for m in kept
        ]
        self._items[message_id] = Conversation(stored, set(untrusted), time.monotonic() + hours * 3600)
        self._items.move_to_end(message_id)
        while len(self._items) > MAX_CONVERSATIONS:
            self._items.popitem(last=False)
