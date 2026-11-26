"""Publish-now recovery: unknown channel state must not allow a second send."""

from __future__ import annotations

from unittest.mock import AsyncMock

import core.messages as msg
from core.exceptions import PublishStateUnknownError
from handlers.moderator import publish_now
from handlers.moderator._helpers import _return_to_viewing_post
from states.moderator import ModeratorReview
from tests.helpers import (
    FakeSessionFactory,
    FakeState,
    make_callback,
    make_message,
    make_publication,
    make_submission,
    make_user,
)


def _confirm_state() -> FakeState:
    return FakeState(
        {
            "sub_id": 9,
            "media_message_ids": [10],
            "actions_message_id": 11,
            "schedule_message_id": 12,
        }
    )


def _patch_common(monkeypatch, *, submission, transition) -> AsyncMock:
    monkeypatch.setattr(
        publish_now, "get_submission_with_user", AsyncMock(return_value=submission)
    )
    monkeypatch.setattr(publish_now.edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(publish_now, "transition_submission_status", transition)
    monkeypatch.setattr(publish_now, "_delete_tracked_messages", AsyncMock())


async def test_unknown_state_marks_publication_dead_and_does_not_revert(monkeypatch) -> None:
    main_session = AsyncMock()
    recovery_session = AsyncMock()
    state = _confirm_state()
    callback = make_callback(message=make_message())
    db_user = make_user(user_id=2, telegram_id=202)
    submission = make_submission(sub_id=9, status="pending")
    publication = make_publication(pub_id=3, submission_id=9)
    transition = AsyncMock(return_value=True)

    _patch_common(monkeypatch, submission=submission, transition=transition)
    monkeypatch.setattr(
        publish_now, "create_publication", AsyncMock(return_value=publication)
    )
    monkeypatch.setattr(
        publish_now,
        "publish_post",
        AsyncMock(side_effect=PublishStateUnknownError(3, 9)),
    )
    get_pub = AsyncMock(return_value=publication)
    monkeypatch.setattr(publish_now, "get_publication", get_pub)
    delete_pub = AsyncMock()
    monkeypatch.setattr(publish_now, "delete_publication", delete_pub)
    mark_dead = AsyncMock(return_value=True)
    monkeypatch.setattr(publish_now, "mark_publication_dead", mark_dead)
    monkeypatch.setattr(publish_now, "session_factory", FakeSessionFactory(recovery_session))

    await publish_now.handle_publish_now_confirm(callback, main_session, state, db_user)

    # Only the initial claim ran: the status stays scheduled, the row is not dropped.
    transition.assert_awaited_once()
    assert transition.await_args.args == (main_session, 9, "scheduled")
    get_pub.assert_not_awaited()
    delete_pub.assert_not_awaited()
    # Dead rows are skipped by restart recovery, so the post cannot go out twice.
    mark_dead.assert_awaited_once_with(recovery_session, publication.id)
    recovery_session.commit.assert_awaited_once()

    assert state.state == ModeratorReview.viewing_post
    assert state.data["sub_id"] == 9
    assert state.data["media_message_ids"] == [10]
    assert state.data["actions_message_id"] == 11
    assert state.data["schedule_message_id"] is None
    assert state.data["prompt_message_id"] is None

    callback.message.answer.assert_awaited_once_with(
        msg.PUBLISH_NOW_STATE_UNKNOWN.format(sub_id=9)
    )
    callback.answer.assert_awaited_once_with()


async def test_unknown_state_survives_mark_dead_failure_and_still_warns_moderator(
    monkeypatch,
) -> None:
    main_session = AsyncMock()
    recovery_session = AsyncMock()
    state = _confirm_state()
    callback = make_callback(message=make_message())
    db_user = make_user(user_id=2, telegram_id=202)
    submission = make_submission(sub_id=9, status="pending")
    publication = make_publication(pub_id=3, submission_id=9)
    transition = AsyncMock(return_value=True)

    _patch_common(monkeypatch, submission=submission, transition=transition)
    monkeypatch.setattr(
        publish_now, "create_publication", AsyncMock(return_value=publication)
    )
    monkeypatch.setattr(
        publish_now,
        "publish_post",
        AsyncMock(side_effect=PublishStateUnknownError(3, 9)),
    )
    monkeypatch.setattr(publish_now, "get_publication", AsyncMock(return_value=publication))
    delete_pub = AsyncMock()
    monkeypatch.setattr(publish_now, "delete_publication", delete_pub)
    monkeypatch.setattr(
        publish_now,
        "mark_publication_dead",
        AsyncMock(side_effect=RuntimeError("db down")),
    )
    monkeypatch.setattr(publish_now, "session_factory", FakeSessionFactory(recovery_session))

    await publish_now.handle_publish_now_confirm(callback, main_session, state, db_user)

    # A failed mark-dead is logged, not allowed to skip the warning.
    delete_pub.assert_not_awaited()
    assert state.state == ModeratorReview.viewing_post
    callback.message.answer.assert_awaited_once_with(
        msg.PUBLISH_NOW_STATE_UNKNOWN.format(sub_id=9)
    )
    callback.answer.assert_awaited_once_with()


async def test_generic_error_reverts_status_and_deletes_publication(monkeypatch) -> None:
    main_session = AsyncMock()
    recovery_session = AsyncMock()
    state = _confirm_state()
    callback = make_callback(message=make_message())
    db_user = make_user(user_id=2, telegram_id=202)
    submission = make_submission(sub_id=9, status="pending")
    publication = make_publication(pub_id=3, submission_id=9)
    transition = AsyncMock(side_effect=[True, True])

    _patch_common(monkeypatch, submission=submission, transition=transition)
    monkeypatch.setattr(
        publish_now, "create_publication", AsyncMock(return_value=publication)
    )
    monkeypatch.setattr(
        publish_now, "publish_post", AsyncMock(side_effect=RuntimeError("boom"))
    )
    monkeypatch.setattr(publish_now, "get_publication", AsyncMock(return_value=publication))
    delete_pub = AsyncMock()
    monkeypatch.setattr(publish_now, "delete_publication", delete_pub)
    mark_dead = AsyncMock()
    monkeypatch.setattr(publish_now, "mark_publication_dead", mark_dead)
    monkeypatch.setattr(publish_now, "session_factory", FakeSessionFactory(recovery_session))

    await publish_now.handle_publish_now_confirm(callback, main_session, state, db_user)

    assert transition.await_count == 2
    assert transition.await_args_list[1].args == (recovery_session, 9, "pending")
    assert transition.await_args_list[1].kwargs == {"expected": {"scheduled"}}
    delete_pub.assert_awaited_once_with(recovery_session, publication.id)
    mark_dead.assert_not_awaited()

    assert state.state == ModeratorReview.viewing_post
    callback.message.answer.assert_awaited_once_with(
        msg.PUBLISH_NOW_FAILED.format(sub_id=9, error="boom")
    )
    callback.answer.assert_awaited_once_with()


async def test_return_to_viewing_post_keeps_media_and_drops_dialog_message_ids() -> None:
    state = FakeState({"wizard_message_id": 77})
    data = {
        "sub_id": 9,
        "media_message_ids": [10, 11],
        "actions_message_id": 12,
        "schedule_message_id": 13,
        "prompt_message_id": 14,
    }

    await _return_to_viewing_post(state, 9, data)

    assert state.state == ModeratorReview.viewing_post
    assert state.data["sub_id"] == 9
    assert state.data["media_message_ids"] == [10, 11]
    assert state.data["actions_message_id"] == 12
    assert state.data["schedule_message_id"] is None
    assert state.data["prompt_message_id"] is None
    # Keys not owned by the helper are left untouched.
    assert state.data["wizard_message_id"] == 77
