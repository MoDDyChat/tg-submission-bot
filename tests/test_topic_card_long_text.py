"""Detached-description layout for long text-only topic cards."""

from __future__ import annotations

from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from aiogram.exceptions import TelegramBadRequest

from core.config import config
from core.messages import TOPIC_CARD_DESCRIPTION_DETACHED
from db.models import UserTopic
from services import topics
from tests.helpers import (
    FakeSessionFactory,
    make_bot,
    make_media,
    make_sent_message,
    make_submission,
)
from utils.tags import MAX_TEXT_CAPTION, strip_html_for_length

LONG_CAPTION = "А" * 4090


def _card_topic(topic_id: int = 10) -> UserTopic:
    topic = UserTopic()
    topic.user_id = 1
    topic.topic_id = topic_id
    topic.current_status_key = "pending"
    return topic


def _render_env():
    """Patch the DB lookups a card render performs."""
    return (
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
    )


def _update_env(topic: UserTopic | None = None):
    return (
        patch.object(
            topics, "get_user_topic", AsyncMock(return_value=topic or _card_topic())
        ),
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
    )


def _card(**overrides) -> topics._CardRepair:
    values = dict(
        sub_id=41,
        message_id=741,
        text="card text",
        markup=None,
        target_hash="target-digest",
        original_hash="stale-digest",
        description=LONG_CAPTION,
        description_message_id=910,
        description_topic_id=10,
    )
    values.update(overrides)
    return topics._CardRepair(**values)


# ── layout decision ─────────────────────────────────────────────────

def test_should_detach_description_boundary() -> None:
    """One char under the reserve-adjusted limit stays inline, one over splits."""
    sub = make_submission(sub_id=50, media=[], caption="x")
    base = (
        len(
            strip_html_for_length(
                topics._format_topic_card_text(sub, detached=False)
            )
        )
        - len("x")
    )
    threshold = MAX_TEXT_CAPTION - topics._CARD_LAYOUT_RESERVE

    sub.caption = "x" * (threshold - base)
    assert topics._should_detach_description(sub) is False

    sub.caption = "x" * (threshold - base + 1)
    assert topics._should_detach_description(sub) is True


def test_should_detach_description_never_for_media_post() -> None:
    """A media caption is capped well below the text limit — never splits."""
    sub = make_submission(sub_id=51, media=[make_media()], caption=LONG_CAPTION)

    assert topics._should_detach_description(sub) is False


# ── post_submission_card ────────────────────────────────────────────

async def test_post_long_text_sends_description_then_stub_card() -> None:
    bot = make_bot()
    bot.send_message.side_effect = [make_sent_message(801), make_sent_message(802)]
    session = AsyncMock()
    sub = make_submission(sub_id=10, media=[], caption=LONG_CAPTION)

    save = AsyncMock()
    mark = AsyncMock()
    with (
        patch.object(topics, "ensure_user_topic", AsyncMock(return_value=5)),
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
        patch.object(topics, "save_topic_card_ids", save),
        patch.object(topics, "mark_card_rendered", mark),
    ):
        media_ids, card_id = await topics.post_submission_card(bot, session, sub)

    assert (media_ids, card_id) == ([801], 802)
    desc_call, card_call = bot.send_message.await_args_list
    assert desc_call.kwargs["text"] == LONG_CAPTION
    assert desc_call.kwargs["message_thread_id"] == 5

    card_text = card_call.kwargs["text"]
    assert TOPIC_CARD_DESCRIPTION_DETACHED in card_text
    assert "А" * 50 not in card_text
    assert len(strip_html_for_length(card_text)) <= MAX_TEXT_CAPTION

    save.assert_awaited_once_with(session, 10, [801], 802)
    # The hash includes the caption, otherwise a later caption edit inside the
    # separate message would not register as drift.
    mark.assert_awaited_once_with(
        session,
        10,
        topics._card_render_hash(
            card_text, card_call.kwargs["reply_markup"], LONG_CAPTION
        ),
    )


async def test_post_long_text_card_failure_deletes_sent_description() -> None:
    """The description ID is part of the compensation, not an orphan."""
    bot = make_bot()
    bot.send_message.side_effect = [make_sent_message(803), RuntimeError("card down")]
    session = AsyncMock()
    sub = make_submission(sub_id=11, media=[], caption=LONG_CAPTION)

    save = AsyncMock()
    with (
        patch.object(topics, "ensure_user_topic", AsyncMock(return_value=5)),
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
        patch.object(topics, "save_topic_card_ids", save),
        patch.object(topics, "mark_card_rendered", AsyncMock()),
        pytest.raises(RuntimeError),
    ):
        await topics.post_submission_card(bot, session, sub)

    assert [call.args[1] for call in bot.delete_message.await_args_list] == [803]
    save.assert_not_awaited()


async def test_post_short_text_keeps_caption_inside_card() -> None:
    bot = make_bot()
    bot.send_message.return_value = make_sent_message(804)
    session = AsyncMock()
    sub = make_submission(sub_id=12, media=[], caption="Короткий текст")

    with (
        patch.object(topics, "ensure_user_topic", AsyncMock(return_value=5)),
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
        patch.object(topics, "save_topic_card_ids", AsyncMock()),
        patch.object(topics, "mark_card_rendered", AsyncMock()),
    ):
        media_ids, card_id = await topics.post_submission_card(bot, session, sub)

    assert (media_ids, card_id) == ([], 804)
    bot.send_message.assert_awaited_once()
    card_text = bot.send_message.await_args.kwargs["text"]
    assert "<b>Описание:</b>" in card_text
    assert "Короткий текст" in card_text


# ── render follows the saved layout ─────────────────────────────────

async def test_saved_detached_layout_renders_stub_and_hashes_stably() -> None:
    bot = make_bot()
    session = AsyncMock()
    sub = make_submission(
        sub_id=13,
        media=[],
        caption="Короткое описание",
        topic_media_message_ids=[900],
    )

    a, b = _render_env()
    with a, b:
        text, kb = await topics._render_submission_card(bot, session, sub)
        again, kb2 = await topics._render_submission_card(bot, session, sub)

    assert TOPIC_CARD_DESCRIPTION_DETACHED in text
    assert "Короткое описание" not in text
    assert topics._should_detach_description(sub) is False
    assert (text, kb) == (again, kb2)
    assert topics._card_render_hash(text, kb, sub.caption) == topics._card_render_hash(
        again, kb2, sub.caption
    )


async def test_hash_tracks_caption_while_stub_stays_same() -> None:
    bot = make_bot()
    session = AsyncMock()
    sub = make_submission(
        sub_id=14, media=[], caption=LONG_CAPTION, topic_media_message_ids=[901]
    )

    a, b = _render_env()
    with a, b:
        text, kb = await topics._render_submission_card(bot, session, sub)
        first_hash = topics._card_render_hash(text, kb, sub.caption)

        sub.caption = LONG_CAPTION[:-1] + "!"
        text2, kb2 = await topics._render_submission_card(bot, session, sub)
        second_hash = topics._card_render_hash(text2, kb2, sub.caption)

    assert text == text2  # the stub in the card never changes
    assert first_hash != second_hash  # the payload digest still notices


# ── update_submission_card layout switch ────────────────────────────

async def test_update_short_to_long_sends_description_and_saves_after_card() -> None:
    bot = make_bot()
    trace: list[str] = []

    def _send(*args, **kwargs):
        trace.append("send")
        return make_sent_message(902)

    bot.send_message.side_effect = _send
    bot.edit_message_text = AsyncMock(
        side_effect=lambda *a, **kw: trace.append("edit")
    )
    save = AsyncMock(side_effect=lambda *a, **kw: trace.append("save"))
    mark = AsyncMock()

    session = AsyncMock()
    sub = make_submission(sub_id=20, media=[], caption=LONG_CAPTION)
    sub.topic_card_message_id = 500
    sub.user_id = 1

    a, b, c = _update_env()
    with (
        a,
        b,
        c,
        patch.object(topics, "save_topic_card_ids", save),
        patch.object(topics, "mark_card_rendered", mark),
    ):
        result = await topics.update_submission_card(bot, session, sub)

    assert result is True
    assert trace == ["send", "edit", "save"]
    assert bot.send_message.await_args.kwargs["text"] == LONG_CAPTION
    assert bot.send_message.await_args.kwargs["message_thread_id"] == 10

    card_text = bot.edit_message_text.await_args.kwargs["text"]
    assert TOPIC_CARD_DESCRIPTION_DETACHED in card_text
    assert len(strip_html_for_length(card_text)) <= MAX_TEXT_CAPTION

    save.assert_awaited_once_with(session, 20, [902], 500)
    assert sub.topic_media_message_ids == [902]
    mark.assert_awaited_once_with(
        session,
        20,
        topics._card_render_hash(
            card_text, bot.edit_message_text.await_args.kwargs["reply_markup"], LONG_CAPTION
        ),
    )


async def test_update_short_to_long_render_failure_sends_nothing() -> None:
    """The render fails before the split: no description message is left untracked."""
    bot = make_bot()
    save = AsyncMock()
    sub = make_submission(sub_id=21, media=[], caption=LONG_CAPTION)
    sub.topic_card_message_id = 501
    sub.user_id = 1

    with (
        patch.object(topics, "get_user_topic", AsyncMock(return_value=_card_topic())),
        patch.object(
            topics, "get_publication_by_submission",
            AsyncMock(side_effect=RuntimeError("db down")),
        ),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
        patch.object(topics, "save_topic_card_ids", save),
        pytest.raises(RuntimeError),
    ):
        await topics.update_submission_card(bot, AsyncMock(), sub)

    bot.send_message.assert_not_awaited()
    save.assert_not_awaited()

async def test_update_long_to_short_deletes_description_and_saves_empty_ids() -> None:
    bot = make_bot()
    session = AsyncMock()
    sub = make_submission(
        sub_id=21, media=[], caption="Коротко", topic_media_message_ids=[903]
    )
    sub.topic_card_message_id = 501
    sub.user_id = 1

    save = AsyncMock()
    mark = AsyncMock()
    a, b, c = _update_env()
    with (
        a,
        b,
        c,
        patch.object(topics, "save_topic_card_ids", save),
        patch.object(topics, "mark_card_rendered", mark),
    ):
        result = await topics.update_submission_card(bot, session, sub)

    assert result is True
    bot.delete_message.assert_awaited_once_with(config.moderator_group_id, 903)
    card_text = bot.edit_message_text.await_args.kwargs["text"]
    assert "Коротко" in card_text
    assert TOPIC_CARD_DESCRIPTION_DETACHED not in card_text
    save.assert_awaited_once_with(session, 21, [], 501)
    assert sub.topic_media_message_ids == []
    mark.assert_awaited_once()


async def test_update_long_to_long_description_failure_skips_hash() -> None:
    """A failed description edit leaves the old hash for reconcile to repair."""
    bot = make_bot()
    bot.edit_message_text = AsyncMock(side_effect=[RuntimeError("desc down"), None])
    session = AsyncMock()
    sub = make_submission(
        sub_id=22, media=[], caption=LONG_CAPTION, topic_media_message_ids=[904]
    )
    sub.topic_card_message_id = 502
    sub.user_id = 1

    save = AsyncMock()
    mark = AsyncMock()
    a, b, c = _update_env()
    with (
        a,
        b,
        c,
        patch.object(topics, "save_topic_card_ids", save),
        patch.object(topics, "mark_card_rendered", mark),
    ):
        result = await topics.update_submission_card(bot, session, sub)

    assert result is True
    assert bot.edit_message_text.await_count == 2  # description attempt + card
    save.assert_not_awaited()  # layout unchanged
    mark.assert_not_awaited()


# ── reconcile: _CardRepair / _apply_card_repair ─────────────────────

async def test_card_repair_for_detached_layout_carries_description() -> None:
    bot = make_bot()
    session = AsyncMock()
    sub = make_submission(
        sub_id=30, media=[], caption=LONG_CAPTION, topic_media_message_ids=[910]
    )
    sub.topic_card_message_id = 740
    sub.card_rendered_hash = "stale-digest"
    sub.user_id = 1

    a, b = _render_env()
    with a, b, patch.object(
        topics, "get_user_topic", AsyncMock(return_value=_card_topic())
    ):
        repair = await topics._card_repair_for(bot, session, sub)

    assert repair is not None
    assert repair.description == LONG_CAPTION
    assert repair.description_message_id == 910
    assert repair.description_topic_id == 10
    assert TOPIC_CARD_DESCRIPTION_DETACHED in repair.text
    assert repair.target_hash == topics._card_render_hash(
        repair.text, repair.markup, LONG_CAPTION
    )


async def test_card_repair_for_unfinished_split_repairs_even_with_matching_hash() -> None:
    """A long caption still inline must be split even if the hash looks in sync."""
    bot = make_bot()
    session = AsyncMock()
    sub = make_submission(sub_id=31, media=[], caption=LONG_CAPTION)
    sub.topic_card_message_id = 742
    sub.user_id = 1

    a, b = _render_env()
    with a, b:
        text, kb = await topics._render_submission_card(
            bot, session, sub, detached=True
        )
    sub.card_rendered_hash = topics._card_render_hash(text, kb, LONG_CAPTION)

    a, b = _render_env()
    with a, b, patch.object(
        topics, "get_user_topic", AsyncMock(return_value=_card_topic())
    ):
        repair = await topics._card_repair_for(bot, session, sub)

    assert repair is not None
    assert repair.description == LONG_CAPTION
    assert repair.description_message_id is None
    assert repair.description_topic_id == 10
    assert repair.text == text


async def test_apply_card_repair_edits_description_then_card_and_records_hash() -> None:
    bot = make_bot()
    repair = _card()
    mark = AsyncMock(return_value=True)

    with patch.object(topics, "mark_card_rendered_if_unchanged", mark):
        applied = await topics._apply_card_repair(
            bot, FakeSessionFactory(AsyncMock()), repair
        )

    assert applied is True
    calls = bot.edit_message_text.await_args_list
    assert calls[0].kwargs["message_id"] == 910
    assert calls[0].kwargs["text"] == LONG_CAPTION
    assert calls[1].kwargs["message_id"] == 741
    assert calls[1].kwargs["text"] == "card text"
    mark.assert_awaited_once_with(ANY, 41, "target-digest", "stale-digest")


async def test_apply_card_repair_skips_hash_when_description_edit_fails() -> None:
    bot = make_bot()
    bot.edit_message_text.side_effect = RuntimeError("desc down")
    mark = AsyncMock()

    with (
        patch.object(topics, "mark_card_rendered_if_unchanged", mark),
        pytest.raises(RuntimeError),
    ):
        await topics._apply_card_repair(
            bot, FakeSessionFactory(AsyncMock()), _card()
        )

    mark.assert_not_awaited()
    bot.edit_message_text.assert_awaited_once()  # the card was never touched


async def test_apply_card_repair_resends_gone_description_and_keeps_card() -> None:
    """A deleted description is re-sent; the live card's IDs are not cleared."""
    bot = make_bot()
    bot.edit_message_text.side_effect = [
        TelegramBadRequest(
            method=MagicMock(), message="Bad Request: message to edit not found"
        ),
        None,
    ]
    bot.send_message.return_value = make_sent_message(911)

    save = AsyncMock(return_value=True)
    mark = AsyncMock(return_value=True)
    clear = AsyncMock()
    with (
        patch.object(topics, "save_topic_card_ids_if_unchanged", save),
        patch.object(topics, "mark_card_rendered_if_unchanged", mark),
        patch.object(topics, "clear_topic_card_ids_if_unchanged", clear),
    ):
        applied = await topics._apply_card_repair(
            bot,
            FakeSessionFactory(AsyncMock()),
            _card(sub_id=41, message_id=741, original_media_ids=(910,)),
        )

    assert applied is True
    assert bot.send_message.await_args.kwargs["message_thread_id"] == 10
    assert bot.send_message.await_args.kwargs["text"] == LONG_CAPTION
    save.assert_awaited_once_with(ANY, 41, [911], 741, [910])
    clear.assert_not_awaited()
    mark.assert_awaited_once_with(ANY, 41, "target-digest", "stale-digest")



async def test_apply_card_repair_drops_resent_description_when_card_replaced() -> None:
    """The card was re-created meanwhile: the resent description is deleted, IDs untouched."""
    bot = make_bot()
    bot.send_message.return_value = make_sent_message(912)
    save = AsyncMock(return_value=False)
    mark = AsyncMock()
    delete = AsyncMock()
    with (
        patch.object(topics, "save_topic_card_ids_if_unchanged", save),
        patch.object(topics, "mark_card_rendered_if_unchanged", mark),
        patch.object(topics, "delete_delivered_card_messages", delete),
    ):
        applied = await topics._apply_card_repair(
            bot,
            FakeSessionFactory(AsyncMock()),
            _card(description_message_id=None, original_media_ids=()),
        )

    assert applied is False
    save.assert_awaited_once_with(ANY, 41, [912], 741, [])
    delete.assert_awaited_once_with(bot, [912], 41)
    bot.edit_message_text.assert_not_awaited()  # the old card is not repainted
    mark.assert_not_awaited()


async def test_apply_card_repair_gone_card_clears_only_if_unchanged() -> None:
    bot = make_bot()
    bot.edit_message_text.side_effect = [
        None,  # description edit
        TelegramBadRequest(
            method=MagicMock(), message="Bad Request: message to edit not found"
        ),
    ]
    clear = AsyncMock(return_value=False)
    with (
        patch.object(topics, "clear_topic_card_ids_if_unchanged", clear),
        patch.object(topics, "clear_topic_card_ids", AsyncMock()) as plain_clear,
    ):
        applied = await topics._apply_card_repair(
            bot, FakeSessionFactory(AsyncMock()), _card()
        )

    assert applied is False
    clear.assert_awaited_once_with(ANY, 41, 741)
    plain_clear.assert_not_awaited()

# ── finalize_submission_card ────────────────────────────────────────

async def test_finalize_detached_edits_description_and_hashes_caption() -> None:
    bot = make_bot()
    session = AsyncMock()
    sub = make_submission(
        sub_id=32,
        media=[],
        caption=LONG_CAPTION,
        status="published",
        topic_media_message_ids=[930],
    )
    sub.topic_card_message_id = 753

    mark = AsyncMock()
    with (
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "mark_card_rendered", mark),
    ):
        result = await topics.finalize_submission_card(bot, session, sub)

    assert result is True
    calls = bot.edit_message_text.await_args_list
    assert calls[0].kwargs["message_id"] == 930
    assert calls[0].kwargs["text"] == LONG_CAPTION
    assert calls[1].kwargs["message_id"] == 753
    assert calls[1].kwargs["reply_markup"] is None
    card_text = calls[1].kwargs["text"]
    assert TOPIC_CARD_DESCRIPTION_DETACHED in card_text
    mark.assert_awaited_once_with(
        session, 32, topics._card_render_hash(card_text, None, LONG_CAPTION)
    )


# ── unloaded media / missing topic guards ───────────────────────────

async def test_unloaded_media_does_not_break_detached_layout() -> None:
    """Reconcile loads submissions without media: the layout must not raise."""
    from sqlalchemy import inspect

    from db.models import Submission

    bot = make_bot()
    session = AsyncMock()
    session.refresh.side_effect = RuntimeError("no greenlet")
    sub = Submission(
        id=60,
        user_id=1,
        caption=LONG_CAPTION,
        tags=[],
        status="pending",
        topic_media_message_ids=[940],
    )
    assert "media" in inspect(sub).unloaded

    a, b = _render_env()
    with a, b:
        text, kb = await topics._render_submission_card(bot, session, sub)

    assert TOPIC_CARD_DESCRIPTION_DETACHED in text
    session.refresh.assert_awaited_once()
    assert topics._card_render_hash(text, kb, LONG_CAPTION)


async def test_apply_card_repair_without_topic_does_not_resend_or_hash() -> None:
    bot = make_bot()
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=MagicMock(), message="Bad Request: message to edit not found"
    )
    mark = AsyncMock()

    with patch.object(topics, "mark_card_rendered_if_unchanged", mark):
        applied = await topics._apply_card_repair(
            bot, FakeSessionFactory(AsyncMock()), _card(description_topic_id=None)
        )

    assert applied is False
    bot.send_message.assert_not_awaited()
    mark.assert_not_awaited()
