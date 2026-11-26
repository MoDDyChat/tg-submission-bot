"""Schedule board chunking and pinned-message reconciliation tests."""

from __future__ import annotations

import datetime as dt
from unittest.mock import AsyncMock, MagicMock

from aiogram.exceptions import TelegramAPIError, TelegramServerError

from services import pinned_message, topics_queue


def _schedule_lines(count: int, author: str = "Я" * 18) -> list[str]:
    lines = ["<b>── Сегодня, 15 июня ──</b>"]
    lines.extend(
        f"<b>12:00</b> · {author} (#{i}) → "
        "<a href='https://t.me/c/1234567890/123456/1234567'>тема</a>"
        for i in range(100000, 100000 + count)
    )
    return lines


def _row(key: str, message_id: int, checksum: str = "old"):
    row = MagicMock()
    row.key = key
    row.chat_id = -1001234567890
    row.message_id = message_id
    row.payload = {"checksum": checksum}
    return row


def test_schedule_chunks_fit_limit_for_long_and_escaped_names() -> None:
    combined_author = (("a" + "́" * 50) * 18)
    for author in ("Я" * 18, combined_author, "&<" * 9):
        chunks = topics_queue._build_schedule_chunks(_schedule_lines(100, author))
        assert len(chunks) > 1
        assert all(len(chunk) <= topics_queue._SCHEDULE_CHUNK_LIMIT for chunk in chunks)


async def test_schedule_author_with_combining_marks_is_capped_before_html_escape(monkeypatch) -> None:
    publication = MagicMock()
    publication.publish_at = dt.datetime(2026, 6, 15, 12, 0, tzinfo=dt.timezone.utc)
    publication.dead_at = None
    publication.submission.id = 100000
    publication.submission.user_id = 7
    publication.submission.user.full_name = (("a" + "́" * 50) * 18)
    publication.submission.user.username = None
    publication.submission.topic_media_message_ids = None
    publication.submission.topic_card_message_id = None
    pubs_result = MagicMock()
    pubs_result.scalars.return_value.all.return_value = [publication]
    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[pubs_result, []])
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    lines = await topics_queue._build_schedule_lines(session)
    rendered_author = lines[-1].split(" · ", 1)[1].split(" (#", 1)[0]
    assert len(rendered_author) == topics_queue._SCHEDULE_MAX_AUTHOR_CHARS + 1
    assert rendered_author.endswith("…")
    assert all(
        len(chunk) <= topics_queue._SCHEDULE_CHUNK_LIMIT
        for chunk in topics_queue._build_schedule_chunks(lines)
    )


async def test_render_splits_schedule_and_uses_stable_keys(monkeypatch) -> None:
    bot = AsyncMock()
    session = AsyncMock()
    chunks = topics_queue._build_schedule_chunks(_schedule_lines(100))
    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=_schedule_lines(100)))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=[]))
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)
    recorded = []

    async def record(_session, key, chat_id, message_id, payload):
        recorded.append(_row(key, message_id, payload["checksum"]))

    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock(side_effect=record))
    bot.send_message.side_effect = [MagicMock(message_id=500 + i) for i in range(len(chunks))]

    await topics_queue._render_schedule_inner(bot, session)

    assert bot.send_message.await_count == len(chunks)
    assert [call.args[1] for call in bot.send_message.await_args_list] == chunks
    assert all(len(call.args[1]) < 4096 for call in bot.send_message.await_args_list)
    assert [row.key for row in recorded] == [topics_queue._schedule_key(i) for i in range(len(chunks))]


async def test_render_deletes_surplus_schedule_parts(monkeypatch) -> None:
    bot = AsyncMock()
    session = AsyncMock()
    lines = ["one line"]
    text = topics_queue._build_schedule_chunks(lines)[0]
    existing = [
        _row("general:schedule", 10, topics_queue.checksum(text)),
        _row("general:schedule:01", 11),
        _row("general:schedule:02", 12),
    ]
    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=lines))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    deleted = AsyncMock()
    monkeypatch.setattr(topics_queue, "delete_system_message", deleted)

    await topics_queue._render_schedule_inner(bot, session)

    assert bot.delete_message.await_args_list[0].args == (-1001234567890, 11)
    assert bot.delete_message.await_args_list[1].args == (-1001234567890, 12)
    assert [call.args[1] for call in deleted.await_args_list] == [
        "general:schedule:01", "general:schedule:02"
    ]


def test_single_dead_only_chunk_keeps_legacy_format() -> None:
    lines = [topics_queue.msg.SCHEDULE_DEAD_HEADER, "dead line", ""]
    header = "📅 <b>Запланированные посты:</b>"
    expected = header + "\n\n" + "\n".join(lines)

    chunks = topics_queue._build_schedule_chunks(lines)

    assert chunks == [expected]
    assert topics_queue.checksum(chunks[0]) == topics_queue.checksum(expected)


async def test_shrunk_schedule_keeps_surplus_parts_when_edit_fails(monkeypatch) -> None:
    bot = AsyncMock()
    session = AsyncMock()
    existing = [
        _row("general:schedule", 10),
        _row("general:schedule:01", 11),
        _row("general:schedule:02", 12),
    ]
    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=["one line"]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    deleted = AsyncMock()
    monkeypatch.setattr(topics_queue, "delete_system_message", deleted)
    bot.edit_message_text.side_effect = TelegramServerError(method=MagicMock(), message="Bad Gateway")

    await topics_queue._render_schedule_inner(bot, session)

    bot.edit_message_text.assert_awaited_once()
    bot.delete_message.assert_not_awaited()
    deleted.assert_not_awaited()


async def test_failed_pin_still_records_message_and_prevents_duplicate(monkeypatch) -> None:
    bot = AsyncMock()
    session = AsyncMock()
    lines = ["one line"]
    rows = []
    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=lines))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(side_effect=lambda *_: rows.copy()))
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)
    bot.send_message.return_value.message_id = 123
    bot.pin_chat_message.side_effect = TelegramAPIError(method=MagicMock(), message="pin failed")

    async def record(_session, key, chat_id, message_id, payload):
        rows.append(_row(key, message_id, payload["checksum"]))

    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock(side_effect=record))

    await topics_queue._render_schedule_inner(bot, session)
    await topics_queue._render_schedule_inner(bot, session)

    bot.send_message.assert_awaited_once()
    assert rows[0].message_id == 123
