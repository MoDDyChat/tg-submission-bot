"""ban_reason is stored as plain text and always shown through html.escape."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from aiogram.types import MessageEntity

from handlers.moderator import author_card
from services import author_card as author_card_service
from tests.helpers import FakeState, make_message, make_user


def _make_stats(first_seen: datetime | None = None) -> MagicMock:
    stats = MagicMock()
    stats.total = 3
    stats.published = 1
    stats.rejected = 1
    stats.pending = 1
    stats.scheduled = 0
    stats.first_seen = first_seen
    return stats


def _patch_ban_reason_handler(monkeypatch, target):
    ban_user_mock = AsyncMock()
    notify_mock = AsyncMock()
    monkeypatch.setattr(author_card, "ban_user", ban_user_mock)
    monkeypatch.setattr(author_card, "get_user_by_id", AsyncMock(return_value=target))
    monkeypatch.setattr(author_card.admin_notifications, "notify_admins", notify_mock)
    monkeypatch.setattr(author_card.topics, "request_topic_title_sync", AsyncMock())
    monkeypatch.setattr(author_card, "request_author_card", AsyncMock())
    return ban_user_mock, notify_mock


# ── build_author_card ────────────────────────────────────────────────

async def test_build_author_card_escapes_special_chars_in_ban_reason(monkeypatch) -> None:
    user = make_user(user_id=1, is_banned=True, ban_reason="a < b & c")
    monkeypatch.setattr(author_card_service, "get_author_stats", AsyncMock(return_value=_make_stats()))
    monkeypatch.setattr(author_card_service.config, "timezone", "UTC")

    text = await author_card_service.build_author_card(AsyncMock(), user)

    assert "a &lt; b &amp; c" in text
    assert "a < b & c" not in text


# ── handle_ban_reason ────────────────────────────────────────────────

async def test_handle_ban_reason_stores_plain_text_not_html(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"author_card_user_id": 9})
    db_user = make_user(user_id=2)
    message = make_message(text="<b>x</b>")
    ban_user_mock, notify_mock = _patch_ban_reason_handler(monkeypatch, make_user(user_id=9))

    await author_card.handle_ban_reason(message, session, state, db_user)

    ban_user_mock.assert_awaited_once_with(session, 9, "<b>x</b>")
    assert ban_user_mock.await_args.args[2] != "&lt;b&gt;x&lt;/b&gt;"

    # The moderator-facing reply stays HTML: escaped plain text is shown literally.
    reply = message.answer.await_args.args[0]
    assert "&lt;b&gt;x&lt;/b&gt;" in reply
    assert "parse_mode" in message.answer.await_args.kwargs
    # Admin notification carries the same escaped representation.
    action_text = notify_mock.await_args.kwargs["action_text"]
    assert "&lt;b&gt;x&lt;/b&gt;" in action_text
    assert state.cleared is True


async def test_handle_ban_reason_stores_raw_text_when_entities_present(monkeypatch) -> None:
    """reason_html comes from get_html_text (unparsed entities) for display only."""
    session = AsyncMock()
    state = FakeState({"author_card_user_id": 9})
    db_user = make_user(user_id=2)
    message = make_message(
        text="x spam",
        entities=[MessageEntity(type="bold", offset=0, length=1)],
    )
    ban_user_mock, _ = _patch_ban_reason_handler(monkeypatch, make_user(user_id=9))

    await author_card.handle_ban_reason(message, session, state, db_user)

    ban_user_mock.assert_awaited_once_with(session, 9, "x spam")
    reply = message.answer.await_args.args[0]
    assert "<b>x</b> spam" in reply
