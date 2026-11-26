"""Unit tests for the reject flow: ``_finish_reject`` and its handler call sites."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import core.messages as msg
from handlers.moderator import reject
from tests.helpers import FakeState, make_callback, make_message, make_submission, make_user


def _patch_side_effects(monkeypatch) -> SimpleNamespace:
    """Patch everything ``_finish_reject`` calls after a won transition."""
    notify_rejected = AsyncMock()
    finalize_card = AsyncMock()
    title_sync = AsyncMock()
    release_lock = AsyncMock()
    render_queue = Mock()
    render_schedule = AsyncMock()
    dashboard = Mock()
    author_card = Mock()
    drop = AsyncMock(return_value=None)
    cancelled: list[int] = []

    monkeypatch.setattr(reject.topic_notifications, "notify_rejected", notify_rejected)
    monkeypatch.setattr(reject.topics, "finalize_submission_card", finalize_card)
    monkeypatch.setattr(reject.topics, "request_topic_title_sync", title_sync)
    monkeypatch.setattr(reject.edit_lock, "release_lock", release_lock)
    monkeypatch.setattr(reject, "request_queue_render", render_queue)
    monkeypatch.setattr(reject, "_render_schedule", render_schedule)
    monkeypatch.setattr(reject, "request_dashboard", dashboard)
    monkeypatch.setattr(reject, "request_author_card", author_card)
    monkeypatch.setattr(reject, "_drop_pending_publication", drop)
    monkeypatch.setattr(reject, "cancel_scheduled", cancelled.append)

    return SimpleNamespace(
        notify_rejected=notify_rejected,
        finalize_card=finalize_card,
        title_sync=title_sync,
        release_lock=release_lock,
        render_queue=render_queue,
        render_schedule=render_schedule,
        dashboard=dashboard,
        author_card=author_card,
        drop=drop,
        cancelled=cancelled,
    )


async def test_finish_reject_lost_transition_returns_false_without_side_effects(
    monkeypatch,
) -> None:
    session = AsyncMock()
    sub = make_submission(sub_id=7, status="pending")
    db_user = make_user(user_id=2, telegram_id=202)
    effects = _patch_side_effects(monkeypatch)

    monkeypatch.setattr(reject, "transition_submission_status", AsyncMock(return_value=False))

    result = await reject._finish_reject(
        AsyncMock(), session, sub, 7, db_user, reason_html="<b>No</b>", reason_text="No",
    )

    assert result is False
    effects.drop.assert_not_awaited()
    session.commit.assert_not_awaited()
    effects.notify_rejected.assert_not_awaited()
    effects.finalize_card.assert_not_awaited()
    effects.release_lock.assert_not_awaited()
    effects.render_queue.assert_not_called()
    assert effects.cancelled == []
    assert sub.status == "pending"


async def test_finish_reject_silent_success_notifies_silent_and_skips_schedule(
    monkeypatch,
) -> None:
    session = AsyncMock()
    sub = make_submission(sub_id=7, status="pending")
    sub_user = sub.user
    db_user = make_user(user_id=2, telegram_id=202)
    effects = _patch_side_effects(monkeypatch)
    bot = AsyncMock()

    monkeypatch.setattr(reject, "transition_submission_status", AsyncMock(return_value=True))

    result = await reject._finish_reject(bot, session, sub, 7, db_user, reason_html=None)

    assert result is True
    effects.drop.assert_awaited_once_with(session, 7)
    session.commit.assert_awaited_once()
    effects.notify_rejected.assert_awaited_once_with(
        bot, session, sub, db_user, reason=None, silent=True,
    )
    effects.finalize_card.assert_awaited_once_with(bot, session, sub)
    effects.title_sync.assert_awaited_once_with(session, sub_user.id)
    effects.release_lock.assert_awaited_once_with(session, "submission", "7", db_user.id)
    assert effects.cancelled == []
    effects.render_schedule.assert_not_awaited()
    effects.render_queue.assert_called_once()
    effects.dashboard.assert_called_once()
    effects.author_card.assert_called_once_with(sub_user.id)
    assert sub.status == "rejected"


async def test_finish_reject_with_reason_cancels_dropped_publication_and_rerenders_schedule(
    monkeypatch,
) -> None:
    session = AsyncMock()
    sub = make_submission(sub_id=7, status="scheduled")
    db_user = make_user(user_id=2, telegram_id=202)
    effects = _patch_side_effects(monkeypatch)
    effects.drop.return_value = 42
    bot = AsyncMock()

    monkeypatch.setattr(reject, "transition_submission_status", AsyncMock(return_value=True))

    result = await reject._finish_reject(
        bot, session, sub, 7, db_user,
        reason_html="<b>No</b>", reason_text="No",
    )

    assert result is True
    effects.notify_rejected.assert_awaited_once_with(
        bot, session, sub, db_user, reason="<b>No</b>", silent=False,
    )
    assert effects.cancelled == [42]
    effects.render_schedule.assert_awaited_once_with(bot, session)


# ── handler call sites: lock loss and lost transition ────────────────


async def test_handle_reject_lock_lost_alerts_without_sending_prompt(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 7, "media_message_ids": [10, 11]})
    callback = make_callback(message=make_message())
    db_user = make_user()

    monkeypatch.setattr(
        reject, "get_submission_with_user", AsyncMock(return_value=make_submission(sub_id=7))
    )
    monkeypatch.setattr(reject.edit_lock, "extend_lock", AsyncMock(return_value=False))

    await reject.handle_reject(callback, AsyncMock(sub_id=7), session, state, db_user)

    callback.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST, show_alert=True)
    assert state.cleared is True
    assert state.state is None
    callback.message.answer.assert_not_awaited()
    # Starting the dialog is not a cleanup point: tracked messages stay put.
    callback.bot.delete_message.assert_not_awaited()


async def test_handle_reject_reason_lock_lost_skips_lookup_and_transition(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 7})
    message = make_message(text="Reason")
    db_user = make_user()
    lookup = AsyncMock(return_value=make_submission(sub_id=7))
    transition = AsyncMock(return_value=True)

    monkeypatch.setattr(reject, "get_submission_with_user", lookup)
    monkeypatch.setattr(reject.edit_lock, "extend_lock", AsyncMock(return_value=False))
    monkeypatch.setattr(reject, "transition_submission_status", transition)

    await reject.handle_reject_reason(message, session, state, db_user)

    message.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST)
    lookup.assert_not_awaited()
    transition.assert_not_awaited()
    assert state.cleared is True


async def test_handle_reject_reason_lost_transition_keeps_tracked_messages(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 7, "media_message_ids": [10], "actions_message_id": 11})
    message = make_message(text="Reason")
    db_user = make_user(user_id=2, telegram_id=202)
    delete_tracked = AsyncMock()

    monkeypatch.setattr(
        reject, "get_submission_with_user", AsyncMock(return_value=make_submission(sub_id=7))
    )
    monkeypatch.setattr(reject.edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(reject, "transition_submission_status", AsyncMock(return_value=False))
    monkeypatch.setattr(reject, "_delete_tracked_messages", delete_tracked)

    await reject.handle_reject_reason(message, session, state, db_user)

    message.answer.assert_awaited_once_with(msg.SUBMISSION_NOT_AVAILABLE)
    assert state.cleared is True
    # The winner's flow owns the preview/media; the loser must not delete them.
    message.delete.assert_not_awaited()
    delete_tracked.assert_not_awaited()
    message.bot.send_message.assert_not_awaited()


async def test_handle_reject_silent_lost_transition_keeps_state_and_tracked(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 7, "media_message_ids": [10]})
    callback = make_callback(message=make_message())
    db_user = make_user()
    delete_tracked = AsyncMock()

    monkeypatch.setattr(
        reject, "get_submission_with_user", AsyncMock(return_value=make_submission(sub_id=7))
    )
    monkeypatch.setattr(reject.edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(reject, "transition_submission_status", AsyncMock(return_value=False))
    monkeypatch.setattr(reject, "_delete_tracked_messages", delete_tracked)

    await reject.handle_reject_silent(callback, AsyncMock(sub_id=7), session, state, db_user)

    callback.answer.assert_awaited_once_with(msg.SUBMISSION_NOT_AVAILABLE, show_alert=True)
    # The silent path keeps the FSM state so the moderator can retry the card.
    assert state.cleared is False
    delete_tracked.assert_not_awaited()
    callback.message.answer.assert_not_awaited()
