"""/cancel inside ContactViewer.writing_message must revert to the post, not drop it.

``handle_contact_start`` records ``sub_id`` so ``cmd_moderator_cancel`` takes the
sub-state branch: it extends the submission lock, removes only the prompt, and
returns to ``ModeratorReview.viewing_post`` keeping media and action buttons.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import core.messages as msg
from handlers import contact
from handlers.moderator import cmd_moderator_cancel
from services import edit_lock
from states.moderator import ModeratorReview
from tests.helpers import FakeState, make_callback, make_message, make_submission, make_user


async def test_contact_start_records_sub_id_for_cancel() -> None:
    state = FakeState()
    callback = make_callback()

    await contact.handle_contact_start(callback, AsyncMock(sub_id=5), state)

    assert state.data["contact_sub_id"] == 5
    assert state.data["sub_id"] == 5


async def test_contact_cancel_keeps_post_and_returns_to_viewing(monkeypatch) -> None:
    state = FakeState({"media_message_ids": [10, 11], "actions_message_id": 12})
    await contact.handle_contact_start(make_callback(), AsyncMock(sub_id=5), state)

    extend_lock = AsyncMock(return_value=True)
    monkeypatch.setattr(edit_lock, "extend_lock", extend_lock)
    monkeypatch.setattr(
        "handlers.moderator.get_submission_with_user",
        AsyncMock(return_value=make_submission(sub_id=5, status="pending")),
    )

    message = make_message()
    db_user = make_user()

    await cmd_moderator_cancel(message, AsyncMock(), state, db_user)

    assert state.state == ModeratorReview.viewing_post
    assert state.cleared is False
    assert state.data["sub_id"] == 5
    assert state.data["contact_sub_id"] is None
    assert state.data["media_message_ids"] == [10, 11]
    assert state.data["actions_message_id"] == 12
    message.answer.assert_awaited_once_with(msg.CANCEL_REVERTED)

    extend_lock.assert_awaited_once()
    lock_args = extend_lock.await_args.args
    assert lock_args[1:4] == ("submission", "5", db_user.id)

    # Media preview and action buttons must survive the cancel.
    deleted_ids = [call.args[1] for call in message.bot.delete_message.await_args_list]
    assert 10 not in deleted_ids
    assert 11 not in deleted_ids
    assert 12 not in deleted_ids


async def test_contact_cancel_lock_lost_clears_fsm(monkeypatch) -> None:
    state = FakeState({"media_message_ids": [10, 11], "actions_message_id": 12})
    await contact.handle_contact_start(make_callback(), AsyncMock(sub_id=5), state)

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=False))

    message = make_message()

    await cmd_moderator_cancel(message, AsyncMock(), state, make_user())

    assert state.cleared is True
    message.answer.assert_awaited_once_with(msg.MODERATOR_LOCK_LOST)


async def test_stale_contact_button_keeps_open_review_on_cancel(monkeypatch) -> None:
    """Old contact button of post A while post B is open: /cancel returns to B."""
    state = FakeState({"sub_id": 7, "media_message_ids": [20], "actions_message_id": 21})
    await contact.handle_contact_start(make_callback(), AsyncMock(sub_id=5), state)

    assert state.data["contact_sub_id"] == 5
    assert state.data["sub_id"] == 7

    extend_lock = AsyncMock(return_value=True)
    monkeypatch.setattr(edit_lock, "extend_lock", extend_lock)
    monkeypatch.setattr(
        "handlers.moderator.get_submission_with_user",
        AsyncMock(return_value=make_submission(sub_id=7, status="pending")),
    )
    monkeypatch.setattr("handlers.moderator.submission_actions_kb", lambda sid, status: (sid, status))

    message = make_message()
    db_user = make_user()

    await cmd_moderator_cancel(message, AsyncMock(), state, db_user)

    assert state.state == ModeratorReview.viewing_post
    assert state.data["sub_id"] == 7
    assert extend_lock.await_args.args[1:4] == ("submission", "7", db_user.id)
    edit_kwargs = message.bot.edit_message_reply_markup.await_args.kwargs
    assert edit_kwargs["message_id"] == 21
    assert edit_kwargs["reply_markup"] == (7, "pending")
