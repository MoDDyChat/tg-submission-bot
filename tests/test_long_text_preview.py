"""Long descriptions: preview and confirmation screens split into two messages."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

import core.messages as msg
from handlers.moderator import publish_now, schedule, view
from services import edit_lock
from services.schedule_occupancy import DayOccupancy
from keyboards.callbacks import SubmissionCB, TimeCB
from tests.helpers import FakeState, make_callback, make_message, make_sent_message, make_submission, make_user
from utils import formatting
from utils.tags import MAX_TEXT_CAPTION, strip_html_for_length

# Подпись у самого лимита текстового поста: сама по себе влезает в 4096,
# но вместе с шапкой превью или экраном подтверждения — уже нет.
_CAPTION_AT_LIMIT = "x" * 4090
_TAGS = ["Art"]


# --- render_submission_view -------------------------------------------------


async def test_text_only_post_at_limit_is_sent_as_two_messages(monkeypatch) -> None:
    sub = make_submission(sub_id=5, caption=_CAPTION_AT_LIMIT)
    message = make_message()
    message.answer.side_effect = [
        make_sent_message(201), make_sent_message(202), make_sent_message(203),
    ]
    state = FakeState()
    monkeypatch.setattr(view, "get_submission_with_user", AsyncMock(return_value=sub))

    assert await view.render_submission_view(message, AsyncMock(), 5, state) is True

    header_call, caption_call, actions_call = message.answer.await_args_list
    assert header_call.args[0] == formatting.format_submission_preview(
        caption=None,
        user_full_name=sub.user.full_name,
        username=sub.user.username,
        media_count=0,
        status=sub.status,
        tags=sub.tags,
    )
    assert _CAPTION_AT_LIMIT not in header_call.args[0]
    assert header_call.kwargs["parse_mode"] == "HTML"
    assert caption_call.args[0] == _CAPTION_AT_LIMIT
    assert caption_call.kwargs["parse_mode"] == "HTML"
    assert "reply_markup" in actions_call.kwargs
    assert all(
        len(strip_html_for_length(call.args[0])) <= MAX_TEXT_CAPTION
        for call in (header_call, caption_call, actions_call)
    )
    assert state.data["media_message_ids"] == [201, 202]
    assert state.data["actions_message_id"] == 203


async def test_short_text_only_post_stays_one_message(monkeypatch) -> None:
    sub = make_submission(sub_id=5, caption="Short")
    message = make_message()
    state = FakeState()
    monkeypatch.setattr(view, "get_submission_with_user", AsyncMock(return_value=sub))

    assert await view.render_submission_view(message, AsyncMock(), 5, state) is True

    preview_call, actions_call = message.answer.await_args_list
    assert "Short" in preview_call.args[0]
    assert "reply_markup" in actions_call.kwargs
    assert state.data["media_message_ids"] == [message.answer.return_value.message_id]


# --- build_publication_confirm ----------------------------------------------


def test_build_publication_confirm_detaches_caption_at_limit() -> None:
    publish_at = datetime(2027, 1, 15, 12, 0)

    header, detached = formatting.build_publication_confirm(
        msg.CONFIRM_SCHEDULE,
        sub_id=6,
        caption=_CAPTION_AT_LIMIT,
        publish_at=publish_at,
        tags=_TAGS,
    )

    assert detached == _CAPTION_AT_LIMIT
    assert msg.CONFIRM_DESCRIPTION_DETACHED in header
    assert _CAPTION_AT_LIMIT not in header
    assert "#Art" in header
    assert len(strip_html_for_length(header)) <= MAX_TEXT_CAPTION


def test_build_publication_confirm_keeps_short_caption_inline() -> None:
    publish_at = datetime(2027, 1, 15, 12, 0)

    text, detached = formatting.build_publication_confirm(
        msg.CONFIRM_SCHEDULE,
        sub_id=6,
        caption="Short",
        publish_at=publish_at,
        tags=_TAGS,
    )

    expected = msg.CONFIRM_SCHEDULE.format(
        sub_id=6,
        summary=formatting.format_publication_summary("Short", publish_at, tags=_TAGS),
    )
    assert text == expected
    assert detached is None
    assert msg.CONFIRM_DESCRIPTION_DETACHED not in text


# --- schedule confirmation screen -------------------------------------------


def _patch_schedule(monkeypatch, sub) -> None:
    monkeypatch.setattr(schedule, "get_submission_with_user", AsyncMock(return_value=sub))
    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=True))


async def test_schedule_confirm_sends_long_caption_as_separate_message(monkeypatch) -> None:
    sub = make_submission(sub_id=6, caption=_CAPTION_AT_LIMIT, tags=_TAGS)
    _patch_schedule(monkeypatch, sub)
    callback = make_callback()
    callback.message.answer.side_effect = [make_sent_message(201)]
    state = FakeState({
        "sub_id": 6,
        "pub_year": 2027,
        "pub_month": 1,
        "pub_day": 15,
        "media_message_ids": [10],
    })

    await schedule.handle_pick_minute(
        callback, TimeCB(hour=12, minute=0), AsyncMock(), state, make_user(),
    )

    header = callback.message.edit_text.await_args.args[0]
    assert msg.CONFIRM_DESCRIPTION_DETACHED in header
    assert _CAPTION_AT_LIMIT not in header
    assert "reply_markup" in callback.message.edit_text.await_args.kwargs
    callback.message.answer.assert_awaited_once_with(_CAPTION_AT_LIMIT, parse_mode="HTML")
    assert len(strip_html_for_length(header)) <= MAX_TEXT_CAPTION
    assert len(strip_html_for_length(callback.message.answer.await_args.args[0])) <= MAX_TEXT_CAPTION
    assert state.data["media_message_ids"] == [10, 201]



async def test_schedule_confirm_back_drops_detached_caption(monkeypatch) -> None:
    """«Назад» удаляет отдельное описание: повторный выбор минуты не плодит копии."""
    sub = make_submission(sub_id=6, caption=_CAPTION_AT_LIMIT, tags=_TAGS)
    _patch_schedule(monkeypatch, sub)
    monkeypatch.setattr(
        schedule, "get_day_occupancy", AsyncMock(return_value=DayOccupancy())
    )
    callback = make_callback()
    callback.message.answer.side_effect = [make_sent_message(201), make_sent_message(202)]
    state = FakeState({
        "sub_id": 6,
        "pub_year": 2027,
        "pub_month": 1,
        "pub_day": 15,
        "pub_hour": 12,
        "media_message_ids": [10],
    })

    await schedule.handle_pick_minute(
        callback, TimeCB(hour=12, minute=0), AsyncMock(), state, make_user(),
    )
    await schedule.handle_confirm_back(callback, AsyncMock(), state, make_user())

    callback.bot.delete_message.assert_awaited_once_with(callback.message.chat.id, 201)
    assert state.data["media_message_ids"] == [10]
    assert state.data["confirm_caption_message_id"] is None

    await schedule.handle_pick_minute(
        callback, TimeCB(hour=12, minute=5), AsyncMock(), state, make_user(),
    )
    assert state.data["media_message_ids"] == [10, 202]
    assert state.data["confirm_caption_message_id"] == 202

async def test_schedule_confirm_keeps_short_caption_inline(monkeypatch) -> None:
    sub = make_submission(sub_id=6, caption="Short", tags=_TAGS)
    _patch_schedule(monkeypatch, sub)
    callback = make_callback()
    state = FakeState({
        "sub_id": 6,
        "pub_year": 2027,
        "pub_month": 1,
        "pub_day": 15,
        "media_message_ids": [10],
    })

    await schedule.handle_pick_minute(
        callback, TimeCB(hour=12, minute=0), AsyncMock(), state, make_user(),
    )

    header = callback.message.edit_text.await_args.args[0]
    assert "Short" in header
    assert msg.CONFIRM_DESCRIPTION_DETACHED not in header
    callback.message.answer.assert_not_awaited()
    assert state.data["media_message_ids"] == [10]


# --- publish-now confirmation screen ----------------------------------------


def _patch_publish_now(monkeypatch, sub) -> None:
    monkeypatch.setattr(publish_now, "get_submission_with_user", AsyncMock(return_value=sub))
    monkeypatch.setattr(publish_now.edit_lock, "extend_lock", AsyncMock(return_value=True))


async def test_publish_now_confirm_sends_long_caption_as_separate_message(monkeypatch) -> None:
    sub = make_submission(sub_id=9, status="pending", caption=_CAPTION_AT_LIMIT, tags=_TAGS)
    _patch_publish_now(monkeypatch, sub)
    callback = make_callback()
    callback.message.answer.side_effect = [make_sent_message(201), make_sent_message(202)]
    state = FakeState({"media_message_ids": [10]})

    await publish_now.handle_publish_now_start(
        callback, SubmissionCB(action="publish_now", sub_id=9), AsyncMock(), state, make_user(),
    )

    caption_call, header_call = callback.message.answer.await_args_list
    assert caption_call.args[0] == _CAPTION_AT_LIMIT
    assert caption_call.kwargs["parse_mode"] == "HTML"
    assert msg.CONFIRM_DESCRIPTION_DETACHED in header_call.args[0]
    assert _CAPTION_AT_LIMIT not in header_call.args[0]
    assert "reply_markup" in header_call.kwargs
    assert all(
        len(strip_html_for_length(call.args[0])) <= MAX_TEXT_CAPTION
        for call in (caption_call, header_call)
    )
    assert state.data["media_message_ids"] == [10, 201]
    assert state.data["schedule_message_id"] == 202


async def test_publish_now_confirm_keeps_short_caption_inline(monkeypatch) -> None:
    sub = make_submission(sub_id=9, status="pending", caption="Short", tags=_TAGS)
    _patch_publish_now(monkeypatch, sub)
    callback = make_callback()
    state = FakeState({"media_message_ids": [10]})

    await publish_now.handle_publish_now_start(
        callback, SubmissionCB(action="publish_now", sub_id=9), AsyncMock(), state, make_user(),
    )

    header_call = callback.message.answer.await_args
    assert "Short" in header_call.args[0]
    assert msg.CONFIRM_DESCRIPTION_DETACHED not in header_call.args[0]
    assert "reply_markup" in header_call.kwargs
    callback.message.answer.assert_awaited_once()
    assert state.data["media_message_ids"] == [10]
    assert state.data["schedule_message_id"] == callback.message.answer.return_value.message_id
