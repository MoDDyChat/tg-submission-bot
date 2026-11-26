"""Lock checks in media/schedule handlers go through _ensure_submission_lock."""

from __future__ import annotations

from unittest.mock import AsyncMock

import core.messages as msg
from handlers.moderator import media, schedule
from keyboards.callbacks import CalendarCB
from services import edit_lock
from states.moderator import ModeratorReview
from tests.helpers import FakeState, make_callback, make_media, make_message, make_user


# ── media: callback sites ───────────────────────────────────────────


async def test_media_delete_lock_lost_clears_state_and_alerts(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5, "media_manager_message_id": 7})
    callback = make_callback()

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=False))
    get_media = AsyncMock()
    monkeypatch.setattr(media, "get_submission_media", get_media)

    await media.handle_media_delete(
        callback, AsyncMock(sub_id=5, media_id=1), session, state, make_user(),
    )

    callback.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST, show_alert=True)
    assert state.cleared is True
    get_media.assert_not_awaited()
    session.execute.assert_not_awaited()


async def test_media_delete_lock_kept_proceeds(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5})
    callback = make_callback()
    two_media = [make_media(media_id=1, submission_id=5), make_media(media_id=2, submission_id=5)]

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(media, "get_submission_media", AsyncMock(return_value=two_media))
    monkeypatch.setattr(media, "delete_media_unless_last", AsyncMock(return_value=True))

    await media.handle_media_delete(
        callback, AsyncMock(sub_id=5, media_id=1), session, state, make_user(),
    )

    callback.answer.assert_awaited_once_with(msg.MEDIA_DELETED)
    assert state.cleared is False


async def test_media_add_start_lock_lost_clears_state_and_alerts(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState()
    callback = make_callback()

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=False))

    await media.handle_media_add_start(
        callback, AsyncMock(sub_id=5), session, state, make_user(),
    )

    callback.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST, show_alert=True)
    assert state.cleared is True
    assert state.state is None


# ── media: message site (plain reply, no alert) ─────────────────────


async def test_media_single_media_lock_lost_replies_without_alert(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5})
    message = make_message()

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=False))

    await media.handle_adding_single_media(message, session, state, make_user())

    message.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST)
    assert state.cleared is True
    session.execute.assert_not_awaited()


# ── schedule: state-derived sub_id ──────────────────────────────────


async def test_calendar_day_lock_lost_clears_state_and_alerts(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 6})
    callback = make_callback()
    callback_data = CalendarCB(action="day", year=2027, month=1, day=15)

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=False))
    get_occupancy = AsyncMock()
    monkeypatch.setattr(schedule, "get_day_occupancy", get_occupancy)

    await schedule.handle_calendar_day(callback, callback_data, session, state, make_user())

    callback.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST, show_alert=True)
    assert state.cleared is True
    assert state.state is None
    get_occupancy.assert_not_awaited()
    callback.message.edit_text.assert_not_awaited()


async def test_calendar_day_lock_kept_moves_to_hour_picker(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 6, "media_message_ids": [10]})
    callback = make_callback()
    callback_data = CalendarCB(action="day", year=2027, month=1, day=15)

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(
        schedule, "get_day_occupancy",
        AsyncMock(return_value=schedule.DayOccupancy()),
    )

    await schedule.handle_calendar_day(callback, callback_data, session, state, make_user())

    assert state.state == ModeratorReview.picking_hour
    assert state.data["pub_day"] == 15
    assert state.cleared is False
    callback.answer.assert_awaited_once_with()
