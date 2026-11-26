from __future__ import annotations

from unittest.mock import AsyncMock

from handlers.moderator import review
from tests.helpers import FakeState, make_message, make_submission, make_user


def _patch_locked_post(monkeypatch, owner) -> AsyncMock:
    """Set up cmd_start_review for a post already locked by another moderator."""
    acquire_lock = AsyncMock(return_value=(False, 99))
    monkeypatch.setattr(review, "get_submission_with_user", AsyncMock(return_value=make_submission(sub_id=7, status="pending")))
    monkeypatch.setattr(review, "get_user_by_id", AsyncMock(return_value=owner))
    monkeypatch.setattr(review.edit_lock, "acquire_lock", acquire_lock)
    return acquire_lock


async def test_locked_post_escapes_owner_full_name_in_html(monkeypatch) -> None:
    """The lock owner's name lands in an HTML message, so it must be escaped."""
    owner = make_user(username=None, full_name="<Bob & Co>")
    _patch_locked_post(monkeypatch, owner)
    message = make_message(text="/start review_7")

    await review.cmd_start_review(message, AsyncMock(), FakeState(), make_user(user_id=2, telegram_id=202))

    message.answer.assert_awaited_once()
    text = message.answer.await_args.args[0]
    assert "&lt;Bob &amp; Co&gt;" in text
    assert "<Bob" not in text


async def test_locked_post_uses_at_username(monkeypatch) -> None:
    """A username is shown as an @mention, same as elsewhere in the bot."""
    owner = make_user(username="bob", full_name="Bob")
    _patch_locked_post(monkeypatch, owner)
    message = make_message(text="/start review_7")

    await review.cmd_start_review(message, AsyncMock(), FakeState(), make_user(user_id=2, telegram_id=202))

    text = message.answer.await_args.args[0]
    assert "@bob" in text


async def test_locked_post_falls_back_to_raw_id_when_owner_unknown(monkeypatch) -> None:
    """Without a user row there is nothing to escape — show the stored lock id."""
    _patch_locked_post(monkeypatch, None)
    message = make_message(text="/start review_7")

    await review.cmd_start_review(message, AsyncMock(), FakeState(), make_user(user_id=2, telegram_id=202))

    text = message.answer.await_args.args[0]
    assert "id:99" in text
