"""Tests for services/pinned_message.py — the shared edit/recreate render cycle."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter

from services import pinned_message
from tests.helpers import make_bot

CHAT_ID = -100999
KEY = "general:stats"


def _row(
    message_id: int = 7,
    payload: dict | None = None,
    chat_id: int = CHAT_ID,
):
    """Build a minimal fake system_messages row."""
    row = MagicMock()
    row.key = KEY
    row.chat_id = chat_id
    row.message_id = message_id
    row.payload = payload
    return row


def _bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(method=MagicMock(), message=message)


async def _render(bot, session, existing, text="new text", **kwargs):
    params = {
        "key": KEY,
        "existing": existing,
        "text": text,
        "payload": {"checksum": "cs"},
        "chat_id": CHAT_ID,
        "what": "дашборда",
    }
    params.update(kwargs)
    return await pinned_message.render_pinned_message(bot, session, **params)


# ── is_unchanged ─────────────────────────────────────────────────────

def test_is_unchanged_false_without_row() -> None:
    assert pinned_message.is_unchanged(None, "cs") is False


def test_is_unchanged_false_for_empty_payload() -> None:
    assert pinned_message.is_unchanged(_row(payload=None), "cs") is False
    assert pinned_message.is_unchanged(_row(payload={}), "cs") is False


def test_is_unchanged_false_for_other_checksum() -> None:
    assert pinned_message.is_unchanged(_row(payload={"checksum": "old"}), "cs") is False


def test_is_unchanged_true_for_matching_checksum() -> None:
    assert pinned_message.is_unchanged(_row(payload={"checksum": "cs"}), "cs") is True


# ── edit path ────────────────────────────────────────────────────────

async def test_edit_success_records_without_sending(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    existing = _row(message_id=7)
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    mid = await _render(bot, session, existing)

    assert mid == 7
    bot.edit_message_text.assert_awaited_once_with(
        chat_id=CHAT_ID,
        message_id=7,
        text="new text",
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    bot.send_message.assert_not_awaited()
    bot.pin_chat_message.assert_not_awaited()
    upsert.assert_awaited_once_with(
        session, KEY, CHAT_ID, 7, payload={"checksum": "cs"}
    )
    session.commit.assert_awaited_once()


async def test_edit_passes_reply_markup_when_given(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    kb = MagicMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())

    await _render(bot, session, _row(), reply_markup=kb)

    assert bot.edit_message_text.call_args.kwargs["reply_markup"] is kb


async def test_edit_not_modified_still_records(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = _bad_request(
        "Bad Request: message is not modified: specified new message content"
    )
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    mid = await _render(bot, session, _row(message_id=7))

    assert mid == 7
    bot.send_message.assert_not_awaited()
    upsert.assert_awaited_once_with(
        session, KEY, CHAT_ID, 7, payload={"checksum": "cs"}
    )
    session.commit.assert_awaited_once()


async def test_edit_other_error_returns_none(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = _bad_request("Bad Request: chat not found")
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    delete = AsyncMock()
    monkeypatch.setattr(pinned_message, "delete_system_message", delete)

    mid = await _render(bot, session, _row())

    assert mid is None
    bot.send_message.assert_not_awaited()
    upsert.assert_not_awaited()
    delete.assert_not_awaited()


async def test_retry_after_reraised_when_requested(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = TelegramRetryAfter(
        method=MagicMock(), message="flood", retry_after=5
    )
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    with pytest.raises(TelegramRetryAfter):
        await _render(bot, session, _row(), raise_retry_after=True)

    upsert.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_retry_after_swallowed_without_flag(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = TelegramRetryAfter(
        method=MagicMock(), message="flood", retry_after=5
    )
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    mid = await _render(bot, session, _row())

    assert mid is None
    upsert.assert_not_awaited()
    bot.send_message.assert_not_awaited()


# ── missing message / create path ───────────────────────────────────

async def test_missing_message_recreates_and_records_new_id(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = _bad_request(
        "Bad Request: message to edit not found"
    )
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    mid = await _render(bot, session, _row(message_id=7), thread_id=42)

    assert mid == bot.send_message.return_value.message_id
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["message_thread_id"] == 42
    bot.pin_chat_message.assert_awaited_once_with(
        CHAT_ID, mid, disable_notification=True
    )
    upsert.assert_awaited_once_with(session, KEY, CHAT_ID, mid, payload={"checksum": "cs"})
    session.commit.assert_awaited_once()


async def test_missing_message_without_recreate_drops_record(monkeypatch) -> None:
    """The author card cannot be re-sent — it is the topic's first message."""
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = _bad_request(
        "Bad Request: message to edit not found"
    )
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    delete = AsyncMock()
    monkeypatch.setattr(pinned_message, "delete_system_message", delete)

    mid = await _render(bot, session, _row(), recreate_missing=False)

    assert mid is None
    delete.assert_awaited_once_with(session, KEY)
    session.commit.assert_awaited_once()
    bot.send_message.assert_not_awaited()
    upsert.assert_not_awaited()


async def test_create_when_no_row(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    mid = await _render(bot, session, None)

    assert mid == bot.send_message.return_value.message_id
    bot.edit_message_text.assert_not_awaited()
    sent_kwargs = bot.send_message.call_args.kwargs
    assert sent_kwargs["parse_mode"] == "HTML"
    assert sent_kwargs["disable_notification"] is True
    assert sent_kwargs["disable_web_page_preview"] is True
    assert "message_thread_id" not in sent_kwargs
    assert "reply_markup" not in sent_kwargs
    bot.pin_chat_message.assert_awaited_once_with(
        CHAT_ID, mid, disable_notification=True
    )
    upsert.assert_awaited_once_with(session, KEY, CHAT_ID, mid, payload={"checksum": "cs"})


async def test_create_passes_thread_and_reply_markup(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    kb = MagicMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())

    await _render(bot, session, None, thread_id=42, reply_markup=kb)

    sent_kwargs = bot.send_message.call_args.kwargs
    assert sent_kwargs["message_thread_id"] == 42
    assert sent_kwargs["reply_markup"] is kb


async def test_no_row_without_recreate_does_nothing(monkeypatch) -> None:
    bot = make_bot()
    session = AsyncMock()
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    mid = await _render(bot, session, None, recreate_missing=False)

    assert mid is None
    bot.send_message.assert_not_awaited()
    upsert.assert_not_awaited()


# ── pin failure must not lose the recorded id ───────────────────────

async def test_pin_failure_still_records_id_and_next_pass_edits(monkeypatch) -> None:
    """Audit item 11: a failed pin used to leave no record, so the next render duplicated."""
    bot = make_bot()
    session = AsyncMock()
    bot.edit_message_text.side_effect = _bad_request(
        "Bad Request: message to edit not found"
    )
    bot.pin_chat_message.side_effect = _bad_request("Bad Request: not enough rights")
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    first_mid = await _render(bot, session, _row(message_id=7))

    assert first_mid == bot.send_message.return_value.message_id
    upsert.assert_awaited_once_with(
        session, KEY, CHAT_ID, first_mid, payload={"checksum": "cs"}
    )

    # The next pass finds the recorded row and edits it instead of sending a duplicate.
    bot.edit_message_text.reset_mock()
    bot.edit_message_text.side_effect = None
    recorded = _row(message_id=first_mid)

    second_mid = await _render(bot, session, recorded, text="changed text")

    assert second_mid == first_mid
    bot.edit_message_text.assert_awaited_once()
    bot.send_message.assert_awaited_once()  # still only the first pass
