from __future__ import annotations

from unittest.mock import AsyncMock, Mock, patch

import pytest
from aiogram import Bot
from aiogram.types import (
    InputMediaAnimation,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from handlers.moderator import view
from services import publisher, topics
from tests.helpers import (
    FakeSessionFactory,
    FakeState,
    make_bot,
    make_media,
    make_message,
    make_publication,
    make_sent_message,
    make_submission,
)
from utils import media

_MEDIA_TYPES = [
    # (media_type, InputMedia class, Bot send method, Message answer method)
    ("photo", InputMediaPhoto, "send_photo", "answer_photo"),
    ("video", InputMediaVideo, "send_video", "answer_video"),
    ("animation", InputMediaAnimation, "send_animation", "answer_animation"),
    ("document", InputMediaDocument, "send_document", "answer_document"),
    # Неизвестный тип уходит как документ.
    ("sticker", InputMediaDocument, "send_document", "answer_document"),
]


@pytest.mark.parametrize(
    ("media_type", "expected_cls", "expected_send", "expected_answer"),
    _MEDIA_TYPES,
)
def test_media_types_table(
    media_type: str,
    expected_cls: type,
    expected_send: str,
    expected_answer: str,
) -> None:
    assert media.input_media_class(media_type) is expected_cls
    assert media.send_method_name(media_type) == expected_send
    assert media.answer_method_name(media_type) == expected_answer


@pytest.mark.parametrize(
    ("media_type", "expected_cls", "expected_send", "expected_answer"),
    _MEDIA_TYPES,
)
def test_method_names_resolve_on_aiogram_objects(
    media_type: str,
    expected_cls: type,
    expected_send: str,
    expected_answer: str,
) -> None:
    assert callable(getattr(Bot, media.send_method_name(media_type)))
    assert callable(getattr(Message, media.answer_method_name(media_type)))


@pytest.mark.parametrize(
    ("media_type", "method_name"),
    [
        ("photo", "answer_photo"),
        ("sticker", "answer_document"),
    ],
)
async def test_view_single_media_dispatches_through_shared_table(
    monkeypatch,
    media_type: str,
    method_name: str,
) -> None:
    sub = make_submission(sub_id=5, media=[make_media(submission_id=5, media_type=media_type)])
    message = make_message()
    state = FakeState()
    monkeypatch.setattr(view, "get_submission_with_user", AsyncMock(return_value=sub))

    assert await view.render_submission_view(message, AsyncMock(), 5, state) is True

    send_fn = getattr(message, method_name)
    send_fn.assert_awaited_once()
    sent_call = send_fn.await_args
    assert sent_call.args == ("file-1",)
    assert "Caption" in sent_call.kwargs["caption"]
    assert sent_call.kwargs["parse_mode"] == "HTML"
    assert state.data["media_message_ids"] == [send_fn.return_value.message_id]


async def test_view_media_group_uses_shared_input_classes(monkeypatch) -> None:
    sub = make_submission(
        sub_id=5,
        media=[
            make_media(media_id=1, submission_id=5, file_id="photo-1", media_type="photo"),
            make_media(media_id=2, submission_id=5, file_id="video-1", media_type="video", sort_order=1),
        ],
    )
    message = make_message()
    state = FakeState()
    monkeypatch.setattr(view, "get_submission_with_user", AsyncMock(return_value=sub))

    assert await view.render_submission_view(message, AsyncMock(), 5, state) is True

    group = message.answer_media_group.await_args.args[0]
    assert [type(item) for item in group] == [InputMediaPhoto, InputMediaVideo]
    assert [item.media for item in group] == ["photo-1", "video-1"]
    assert group[0].caption is not None
    assert group[0].parse_mode == "HTML"
    assert group[1].caption is None
    assert group[1].parse_mode is None


def _patch_publisher(monkeypatch, sub, pub) -> None:
    """Patch publisher collaborators so tests only check the Telegram call shape."""
    monkeypatch.setattr(publisher, "get_publication", AsyncMock(return_value=pub))
    monkeypatch.setattr(publisher, "get_submission_with_user", AsyncMock(return_value=sub))
    monkeypatch.setattr(publisher, "mark_published", AsyncMock())
    monkeypatch.setattr(publisher, "update_submission_status", AsyncMock())
    monkeypatch.setattr(publisher.topics_svc, "finalize_submission_card", AsyncMock())
    monkeypatch.setattr(publisher.topics_svc, "request_topic_title_sync", AsyncMock())
    monkeypatch.setattr(publisher.topic_notifications, "notify_published", AsyncMock())
    monkeypatch.setattr(publisher, "request_queue_render", Mock())
    monkeypatch.setattr(publisher, "request_dashboard", Mock())
    monkeypatch.setattr(publisher, "request_author_card", Mock())
    monkeypatch.setattr(publisher, "_render_schedule", AsyncMock())


@pytest.mark.parametrize(
    ("media_type", "method_name"),
    [
        ("photo", "send_photo"),
        ("sticker", "send_document"),
    ],
)
async def test_publish_post_single_media_dispatches_through_shared_table(
    monkeypatch,
    media_type: str,
    method_name: str,
) -> None:
    sub = make_submission(
        status="scheduled",
        tags=["One"],
        media=[make_media(media_type=media_type)],
    )
    pub = make_publication(pub_id=5, submission_id=sub.id)
    _patch_publisher(monkeypatch, sub, pub)
    bot = make_bot()
    getattr(bot, method_name).return_value = make_sent_message(55)

    await publisher.publish_post(bot, FakeSessionFactory(AsyncMock(), AsyncMock()), pub.id, sub.id)

    getattr(bot, method_name).assert_awaited_once_with(
        publisher.config.channel_id,
        "file-1",
        caption="#One\n\nCaption",
        parse_mode="HTML",
    )


async def test_publish_post_media_group_uses_shared_input_classes(monkeypatch) -> None:
    sub = make_submission(
        status="scheduled",
        tags=["One"],
        media=[
            make_media(media_id=1, file_id="f1", media_type="photo"),
            make_media(media_id=2, file_id="f2", media_type="video", sort_order=1),
            make_media(media_id=3, file_id="f3", media_type="sticker", sort_order=2),
        ],
    )
    pub = make_publication(pub_id=5, submission_id=sub.id)
    _patch_publisher(monkeypatch, sub, pub)
    bot = make_bot()
    bot.send_media_group.return_value = [
        make_sent_message(21),
        make_sent_message(22),
        make_sent_message(23),
    ]

    await publisher.publish_post(bot, FakeSessionFactory(AsyncMock(), AsyncMock()), pub.id, sub.id)

    group = bot.send_media_group.await_args.args[1]
    assert [type(item) for item in group] == [
        InputMediaPhoto,
        InputMediaVideo,
        InputMediaDocument,
    ]
    assert [item.media for item in group] == ["f1", "f2", "f3"]
    assert group[0].caption == "#One\n\nCaption"
    assert group[0].parse_mode == "HTML"
    assert group[1].caption is None
    assert group[2].parse_mode is None


async def _post_card(sub, bot):
    with (
        patch.object(topics, "ensure_user_topic", AsyncMock(return_value=5)),
        patch.object(topics, "get_publication_by_submission", AsyncMock(return_value=None)),
        patch.object(topics, "_resolve_card_lock_owner", AsyncMock(return_value=None)),
        patch.object(topics, "save_topic_card_ids", AsyncMock()),
        patch.object(topics, "mark_card_rendered", AsyncMock()),
    ):
        return await topics.post_submission_card(bot, AsyncMock(), sub)


@pytest.mark.parametrize(
    ("media_type", "method_name"),
    [
        ("photo", "send_photo"),
        ("sticker", "send_document"),
    ],
)
async def test_post_submission_card_single_media_dispatches_through_shared_table(
    media_type: str,
    method_name: str,
) -> None:
    bot = make_bot()
    getattr(bot, method_name).return_value = make_sent_message(301)
    bot.send_message.return_value = make_sent_message(302)
    sub = make_submission(
        sub_id=11,
        media=[make_media(file_id="photo-1", media_type=media_type)],
    )

    media_ids, card_id = await _post_card(sub, bot)

    getattr(bot, method_name).assert_awaited_once_with(
        topics.config.moderator_group_id,
        "photo-1",
        message_thread_id=5,
        disable_notification=True,
    )
    assert media_ids == [301]
    assert card_id == 302


async def test_post_submission_card_media_group_uses_shared_input_classes() -> None:
    bot = make_bot()
    bot.send_media_group.return_value = [make_sent_message(401), make_sent_message(402), make_sent_message(403)]
    bot.send_message.return_value = make_sent_message(404)
    sub = make_submission(
        sub_id=12,
        media=[
            make_media(media_id=1, file_id="f1", media_type="photo"),
            make_media(media_id=2, file_id="f2", media_type="video", sort_order=1),
            make_media(media_id=3, file_id="f3", media_type="sticker", sort_order=2),
        ],
    )

    media_ids, card_id = await _post_card(sub, bot)

    group = bot.send_media_group.await_args.args[1]
    assert [type(item) for item in group] == [
        InputMediaPhoto,
        InputMediaVideo,
        InputMediaDocument,
    ]
    assert [item.media for item in group] == ["f1", "f2", "f3"]
    assert media_ids == [401, 402, 403]
    assert card_id == 404
