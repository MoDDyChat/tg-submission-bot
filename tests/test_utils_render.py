"""Tests for utils/render.py — shared checksum and deep-link helpers."""

from __future__ import annotations

import hashlib

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils.render import chat_short, checksum


def _kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="ban", callback_data="ban:1")]]
    )


def test_checksum_text_only_is_md5_of_text() -> None:
    text = "hello <b>world</b>"
    assert checksum(text) == hashlib.md5(text.encode()).hexdigest()


def test_checksum_includes_keyboard_dump() -> None:
    text = "card text"
    kb = _kb()
    expected = hashlib.md5((text + repr(kb.model_dump())).encode()).hexdigest()
    assert checksum(text, kb) == expected
    assert checksum(text, kb) != checksum(text)


def test_chat_short_strips_minus_100_prefix() -> None:
    assert chat_short(-1001234567890) == "1234567890"
