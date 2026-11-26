"""Shared buffer for Telegram media groups (an album arrives as several messages)."""

import asyncio
import time
from typing import Callable

from aiogram.types import Message


class AlbumBuffer:
    """Collects messages of one media_group_id until the album stops arriving."""

    def __init__(self, *, wait: float = 2.0, ttl: float = 300.0) -> None:
        self.wait = wait
        self.ttl = ttl
        self.messages: dict[str, list[Message]] = {}
        self.locks: dict[str, asyncio.Lock] = {}
        self.timestamps: dict[str, float] = {}

    async def add(self, message: Message, on_first: Callable[[str], None]) -> None:
        """Append *message* to its group, calling *on_first(gid)* once per group."""
        group_id = message.media_group_id
        self.timestamps[group_id] = time.monotonic()
        lock = self.locks.setdefault(group_id, asyncio.Lock())
        async with lock:
            if group_id not in self.messages:
                self.messages[group_id] = []
                on_first(group_id)
            self.messages[group_id].append(message)

    def drop_stale(self) -> list[str]:
        """Drop groups whose last message arrived longer than ``ttl`` ago."""
        now = time.monotonic()
        stale = [gid for gid, ts in list(self.timestamps.items()) if now - ts > self.ttl]
        for gid in stale:
            self.messages.pop(gid, None)
            self.locks.pop(gid, None)
            self.timestamps.pop(gid, None)
        return stale

    async def take(self, group_id: str) -> list[Message]:
        """Remove a group and return its messages sorted by message_id."""
        lock = self.locks.pop(group_id, None) or asyncio.Lock()
        async with lock:
            messages = self.messages.pop(group_id, [])
            self.timestamps.pop(group_id, None)
        return sorted(messages, key=lambda message: message.message_id)

    def clear(self) -> None:
        """Drop every buffered group. Used in tests and graceful shutdown."""
        self.messages.clear()
        self.locks.clear()
        self.timestamps.clear()
