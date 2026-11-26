"""Closed-topic reopen path of ``update_submission_card`` / ``finalize_submission_card``.

Both functions share one reopen helper: reopen the topic, redo whatever the
retry needs, retry the card edit and record the card hash only when the whole
render landed.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from aiogram.exceptions import TelegramBadRequest

from db.models import UserTopic
from services import topics
from tests.helpers import make_bot, make_submission


def _topic_closed() -> TelegramBadRequest:
    return TelegramBadRequest(method=MagicMock(), message="Bad Request: TOPIC_CLOSED")


def _user_topic(topic_id: int = 10) -> UserTopic:
    topic = UserTopic()
    topic.user_id = 1
    topic.topic_id = topic_id
    topic.current_status_key = "pending"
    return topic


def _card_env(topic: UserTopic | None = None):
    """Patch the DB lookups the card render performs."""
    return (
        patch.object(
            topics, "get_user_topic", AsyncMock(return_value=topic or _user_topic())
        ),
        patch.object(
            topics, "get_publication_by_submission", AsyncMock(return_value=None)
        ),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
    )


# ── update_submission_card ─────────────────────────────────────────

async def test_update_submission_card_reopen_records_same_hash_as_normal_path() -> None:
    """The reopen path stores the hash of the same payload as a plain edit."""
    sub = make_submission(sub_id=40, status="pending")
    sub.topic_card_message_id = 700
    sub.user_id = 1

    normal_mark = AsyncMock()
    a, b, c = _card_env()
    with a, b, c, patch.object(topics, "mark_card_rendered", normal_mark):
        assert await topics.update_submission_card(make_bot(), AsyncMock(), sub) is True
    assert normal_mark.await_args.args[1] == 40
    normal_hash = normal_mark.await_args.args[2]

    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=[_topic_closed(), None])
    reopened_mark = AsyncMock()
    a, b, c = _card_env()
    with a, b, c, patch.object(topics, "mark_card_rendered", reopened_mark):
        assert await topics.update_submission_card(bot, AsyncMock(), sub) is True

    bot.reopen_forum_topic.assert_awaited_once()
    assert bot.reopen_forum_topic.await_args.kwargs["message_thread_id"] == 10
    assert bot.edit_message_text.await_count == 2
    reopened_mark.assert_awaited_once()
    assert reopened_mark.await_args.args[1] == 40
    assert reopened_mark.await_args.args[2] == normal_hash


async def test_update_submission_card_reopen_failure_returns_false_without_hash() -> None:
    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=_topic_closed())
    bot.reopen_forum_topic = AsyncMock(side_effect=RuntimeError("no rights"))
    sub = make_submission(sub_id=41, status="pending")
    sub.topic_card_message_id = 701
    sub.user_id = 1

    mark = AsyncMock()
    a, b, c = _card_env()
    with a, b, c, patch.object(topics, "mark_card_rendered", mark):
        assert await topics.update_submission_card(bot, AsyncMock(), sub) is False

    bot.reopen_forum_topic.assert_awaited_once()
    assert bot.edit_message_text.await_count == 1
    mark.assert_not_awaited()


async def test_update_submission_card_reopen_skips_hash_when_description_failed() -> None:
    """A failed description edit keeps the card drifted even after a re-edit."""
    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=[_topic_closed(), None])
    sub = make_submission(sub_id=42, status="pending")
    sub.topic_card_message_id = 702
    sub.topic_media_message_ids = [901]
    sub.user_id = 1

    mark = AsyncMock()
    a, b, c = _card_env()
    with (
        a,
        b,
        c,
        patch.object(topics, "mark_card_rendered", mark),
        patch.object(topics, "_should_detach_description", MagicMock(return_value=True)),
        patch.object(topics, "_edit_description_message", AsyncMock(return_value=False)),
    ):
        assert await topics.update_submission_card(bot, AsyncMock(), sub) is True

    assert bot.edit_message_text.await_count == 2
    mark.assert_not_awaited()


# ── finalize_submission_card ───────────────────────────────────────

async def test_finalize_submission_card_reopen_records_hash_without_keyboard() -> None:
    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=[_topic_closed(), None])
    sub = make_submission(sub_id=43, status="published")
    sub.topic_card_message_id = 800
    sub.user_id = 1

    mark = AsyncMock()
    a, b, c = _card_env()
    with a, b, c, patch.object(topics, "mark_card_rendered", mark):
        assert await topics.finalize_submission_card(bot, AsyncMock(), sub) is True

    bot.reopen_forum_topic.assert_awaited_once()
    assert bot.edit_message_text.await_count == 2
    retry_kwargs = bot.edit_message_text.await_args_list[-1].kwargs
    assert retry_kwargs["reply_markup"] is None
    mark.assert_awaited_once()
    assert mark.await_args.args[1] == 43
    assert mark.await_args.args[2] == topics._card_render_hash(
        retry_kwargs["text"], None, None
    )


async def test_finalize_submission_card_reopen_edit_failure_returns_false() -> None:
    bot = make_bot()
    bot.edit_message_text = AsyncMock(
        side_effect=[_topic_closed(), RuntimeError("chat not found")]
    )
    sub = make_submission(sub_id=44, status="published")
    sub.topic_card_message_id = 801
    sub.user_id = 1

    mark = AsyncMock()
    a, b, c = _card_env()
    with a, b, c, patch.object(topics, "mark_card_rendered", mark):
        assert await topics.finalize_submission_card(bot, AsyncMock(), sub) is False

    bot.reopen_forum_topic.assert_awaited_once()
    assert bot.edit_message_text.await_count == 2
    mark.assert_not_awaited()


async def test_finalize_submission_card_reopen_without_topic_returns_false() -> None:
    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=_topic_closed())
    sub = make_submission(sub_id=45, status="published")
    sub.topic_card_message_id = 802
    sub.user_id = 1

    with (
        patch.object(
            topics, "get_publication_by_submission", AsyncMock(return_value=None)
        ),
        patch.object(topics, "get_user_topic", AsyncMock(return_value=None)),
    ):
        assert await topics.finalize_submission_card(bot, AsyncMock(), sub) is False

    bot.reopen_forum_topic.assert_not_awaited()
    assert bot.edit_message_text.await_count == 1


async def test_finalize_submission_card_reopen_skips_hash_when_description_redo_fails() -> None:
    """The reopen hash covers the caption only if the redone edit went through."""
    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=[_topic_closed(), None])
    sub = make_submission(sub_id=46, status="published")
    sub.topic_card_message_id = 803
    sub.topic_media_message_ids = [902]
    sub.user_id = 1

    mark = AsyncMock()
    a, b, c = _card_env()
    with (
        a,
        b,
        c,
        patch.object(topics, "mark_card_rendered", mark),
        patch.object(
            topics, "_edit_description_message", AsyncMock(side_effect=[True, False])
        ),
    ):
        assert await topics.finalize_submission_card(bot, AsyncMock(), sub) is True

    assert bot.edit_message_text.await_count == 2
    mark.assert_not_awaited()
