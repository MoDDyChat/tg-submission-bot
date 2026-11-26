"""Shared helpers for rendering bot-managed pinned messages."""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from aiogram.types import InlineKeyboardMarkup


def checksum(text: str, kb: InlineKeyboardMarkup | None = None) -> str:
    """Digest of the exact message payload sent to Telegram (text + keyboard).

    ``kb`` defaults to ``None`` for text-only boards (queue, schedule,
    dashboard). The keyboard must be part of the checksum: a moderator promotion
    hides the ban button on an author card without changing a single line of the
    card text, so a text-only digest would miss that change.
    """
    payload = text if kb is None else text + repr(kb.model_dump())
    return hashlib.md5(payload.encode()).hexdigest()  # noqa: S324 (non-security checksum)


def chat_short(group_id: int) -> str:
    """Strip the -100 prefix from a supergroup ID for t.me/c/ deep links."""
    return str(abs(group_id))[3:]
