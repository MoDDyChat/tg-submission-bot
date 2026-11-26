"""Unit tests for handlers/moderator/_helpers._ensure_submission_lock."""

from __future__ import annotations

from unittest.mock import AsyncMock

import core.messages as msg
from core.config import config
from handlers.moderator import _helpers as moderator_helpers
from services import edit_lock as edit_lock_service
from tests.helpers import FakeState, make_callback, make_message


async def test_ensure_lock_returns_true_and_keeps_state_when_owned(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5, "actions_message_id": 7})
    message = make_message()
    extend = AsyncMock(return_value=True)
    monkeypatch.setattr(edit_lock_service, "extend_lock", extend)

    result = await moderator_helpers._ensure_submission_lock(
        message, session, state, 3, sub_id=5, alert=False,
    )

    assert result is True
    extend.assert_awaited_once_with(
        session, "submission", "5", 3, ttl_seconds=config.edit_lock_ttl_seconds,
    )
    assert state.cleared is False
    message.answer.assert_not_awaited()
    message.delete.assert_not_awaited()


async def test_ensure_lock_lost_clears_state_and_alerts_callback(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5})
    callback = make_callback()
    monkeypatch.setattr(edit_lock_service, "extend_lock", AsyncMock(return_value=False))

    result = await moderator_helpers._ensure_submission_lock(
        callback, session, state, 3, sub_id=5, alert=True,
    )

    assert result is False
    assert state.cleared is True
    callback.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST, show_alert=True)
    callback.message.delete.assert_not_awaited()


async def test_ensure_lock_lost_deletes_tracked_messages_before_clear(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5, "media_message_ids": [1, 2], "actions_message_id": 3})
    callback = make_callback(message=make_message(message_id=1, chat_id=77))
    deleted: list[int] = []

    async def fake_delete(chat_id, message_id):
        # Cleanup must run while the state still holds the tracked ids.
        assert state.cleared is False
        assert chat_id == 77
        deleted.append(message_id)

    callback.bot.delete_message.side_effect = fake_delete
    monkeypatch.setattr(edit_lock_service, "extend_lock", AsyncMock(return_value=False))

    result = await moderator_helpers._ensure_submission_lock(
        callback, session, state, 3, sub_id=5, alert=False, delete_tracked=True,
    )

    assert result is False
    assert deleted == [1, 2, 3]
    assert state.cleared is True
    callback.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST)


async def test_ensure_lock_lost_deletes_event_message_when_requested(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5})
    message = make_message()
    monkeypatch.setattr(edit_lock_service, "extend_lock", AsyncMock(return_value=False))

    result = await moderator_helpers._ensure_submission_lock(
        message, session, state, 3, sub_id=5, alert=False, delete_event_message=True,
    )

    assert result is False
    assert state.cleared is True
    message.delete.assert_awaited_once()
    message.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST)


async def test_ensure_lock_without_sub_id_anywhere_returns_false(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState()
    message = make_message()
    extend = AsyncMock(return_value=True)
    monkeypatch.setattr(edit_lock_service, "extend_lock", extend)

    result = await moderator_helpers._ensure_submission_lock(
        message, session, state, 3, alert=False,
    )

    assert result is False
    extend.assert_not_awaited()
    message.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST)
