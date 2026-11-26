"""Tests for services/topics_queue.py — queue board rendering logic."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock


from services import pinned_message, topics_queue
from utils import formatting


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_system_message(key: str, chat_id: int, message_id: int, payload: dict | None = None):
    """Build a minimal fake system_message row."""
    row = MagicMock()
    row.key = key
    row.chat_id = chat_id
    row.message_id = message_id
    row.payload = payload or {}
    return row


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# _queue_line unit tests
# ---------------------------------------------------------------------------


def test_queue_line_pending_starts_with_hourglass() -> None:
    line = topics_queue._queue_line(1, "15.06.2026", "Иван", 42, "тема", "pending")
    assert line.startswith("⏳ ")


def test_queue_line_scheduled_starts_with_calendar() -> None:
    line = topics_queue._queue_line(1, "15.06.2026", "Иван", 42, "тема", "scheduled")
    assert line.startswith("📅 ")


def test_queue_line_contains_all_fields() -> None:
    line = topics_queue._queue_line(1, "15.06.2026", "Иван", 42, "тема", "pending")
    assert "<b>1</b>" in line
    assert "15.06.2026" in line
    assert "Иван" in line
    assert "(#42)" in line
    assert "тема" in line


# ---------------------------------------------------------------------------
# _topic_link unit tests
# ---------------------------------------------------------------------------


def _make_sub(media_ids=None, card_id=None):
    sub = MagicMock()
    sub.topic_media_message_ids = media_ids
    sub.topic_card_message_id = card_id
    return sub


def test_topic_link_points_to_first_media_message() -> None:
    link = topics_queue._topic_link("123456", 77, _make_sub([501, 502], 503))
    assert "https://t.me/c/123456/77/501" in link


def test_topic_link_falls_back_to_card_message() -> None:
    link = topics_queue._topic_link("123456", 77, _make_sub(None, 503))
    assert "https://t.me/c/123456/77/503" in link


def test_topic_link_falls_back_to_topic_root() -> None:
    link = topics_queue._topic_link("123456", 77, _make_sub(None, None))
    assert "https://t.me/c/123456/77'" in link


def test_topic_link_without_topic_is_dash() -> None:
    assert topics_queue._topic_link("123456", None, _make_sub([501], 503)) == "—"


async def test_build_queue_lines_escapes_author_html(monkeypatch) -> None:
    """Author display names with HTML-special chars are escaped, not fed raw to Telegram."""
    import datetime

    sub = MagicMock()
    sub.id = 42
    sub.status = "pending"
    sub.user_id = 7
    sub.user.full_name = "<)_,"  # name that broke Telegram HTML parsing
    sub.created_at = datetime.datetime(2026, 6, 15, tzinfo=datetime.timezone.utc)

    subs_result = MagicMock()
    subs_result.scalars.return_value.all.return_value = [sub]
    topics_result = []  # no user topics → link is "—"

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[subs_result, topics_result])
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    lines = await topics_queue._build_queue_lines(session)

    assert len(lines) == 1
    assert "&lt;)_," in lines[0]
    assert "<)_," not in lines[0]


async def test_build_queue_lines_caps_long_author_names(monkeypatch) -> None:
    """A very long profile name is truncated so it cannot break the board layout."""
    import datetime

    sub = MagicMock()
    sub.id = 42
    sub.status = "pending"
    sub.user_id = 7
    sub.user.full_name = "очень длинное имя автора " * 10
    sub.user.username = None
    sub.created_at = datetime.datetime(2026, 6, 15, tzinfo=datetime.timezone.utc)

    subs_result = MagicMock()
    subs_result.scalars.return_value.all.return_value = [sub]
    topics_result = []

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[subs_result, topics_result])
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    lines = await topics_queue._build_queue_lines(session)

    author = lines[0].split(" — ")[1].split(" (#")[0]
    assert formatting._display_width(author) <= formatting.AUTHOR_NAME_MAX_WIDTH
    assert author.endswith("…")


async def test_build_queue_lines_uses_fallback_for_blank_author_name(monkeypatch) -> None:
    """Blank/invisible profile names fall back to @username instead of rendering empty."""
    import datetime

    sub = MagicMock()
    sub.id = 42
    sub.status = "pending"
    sub.user_id = 7
    sub.user.full_name = "  ㅤ "
    sub.user.username = "nick"
    sub.created_at = datetime.datetime(2026, 6, 15, tzinfo=datetime.timezone.utc)

    subs_result = MagicMock()
    subs_result.scalars.return_value.all.return_value = [sub]
    topics_result = []

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[subs_result, topics_result])
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    lines = await topics_queue._build_queue_lines(session)

    assert "@nick (#42)" in lines[0]


async def test_empty_queue_creates_one_chunk(monkeypatch) -> None:
    """Empty queue → single 'Очередь пуста.' chunk is created."""
    bot = AsyncMock()
    session = AsyncMock()
    sent_msg = MagicMock()
    sent_msg.message_id = 42
    bot.send_message.return_value = sent_msg

    monkeypatch.setattr(topics_queue, "_build_queue_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=[]))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    monkeypatch.setattr(topics_queue, "delete_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    await topics_queue._render_queue_inner(bot, session)

    bot.send_message.assert_awaited_once()
    args = bot.send_message.call_args
    assert "Очередь пуста." in args.args[1]
    bot.pin_chat_message.assert_awaited_once()
    upsert.assert_awaited_once()


async def test_surplus_chunks_deleted_on_shrink(monkeypatch) -> None:
    """When queue shrinks to 1 chunk, extra tracked messages are deleted."""
    bot = AsyncMock()
    session = AsyncMock()

    chunk_text = "<b>Очередь постов в предложке:</b>\n<b>1</b>. line"
    cs = topics_queue.checksum(chunk_text)

    # Two existing chunks, but current content only yields one chunk
    existing = [
        _make_system_message("general:queue:00", -100999, 10, {"checksum": cs}),
        _make_system_message("general:queue:01", -100999, 11, {"checksum": "old"}),
    ]

    monkeypatch.setattr(topics_queue, "_build_queue_lines", AsyncMock(return_value=["<b>1</b>. line"]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    delete_msg = AsyncMock()
    monkeypatch.setattr(topics_queue, "delete_system_message", delete_msg)
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)

    await topics_queue._render_queue_inner(bot, session)

    # The surplus chunk (idx 1) should be deleted from Telegram and DB
    bot.delete_message.assert_awaited_once_with(-100999, 11)
    delete_msg.assert_awaited_once_with(session, "general:queue:01")


async def test_event_driven_path_skips_unchanged_checksum(monkeypatch) -> None:
    """Event-driven (force_reconcile=False): same checksum → no Telegram API call."""
    bot = AsyncMock()
    session = AsyncMock()

    chunk_text = "Очередь пуста."
    cs = topics_queue.checksum(chunk_text)
    existing = [
        _make_system_message("general:queue:00", -100999, 7, {"checksum": cs}),
    ]

    monkeypatch.setattr(topics_queue, "_build_queue_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue, "delete_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)

    await topics_queue._render_queue_inner(bot, session, force_reconcile=False)

    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_self_heal_recreates_deleted_chunk_despite_same_checksum(monkeypatch) -> None:
    """Self-heal (force_reconcile=True): missing Telegram message is recreated even if checksum matches."""
    bot = AsyncMock()
    session = AsyncMock()

    chunk_text = "Очередь пуста."
    cs = topics_queue.checksum(chunk_text)
    existing = [
        _make_system_message("general:queue:00", -100999, 99, {"checksum": cs}),
    ]

    # edit_message_text raises "message to edit not found"
    from aiogram.exceptions import TelegramAPIError
    api_error = TelegramAPIError(method=MagicMock(), message="message to edit not found")
    bot.edit_message_text.side_effect = api_error

    sent_msg = MagicMock()
    sent_msg.message_id = 200
    bot.send_message.return_value = sent_msg

    monkeypatch.setattr(topics_queue, "_build_queue_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    monkeypatch.setattr(topics_queue, "delete_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)

    await topics_queue._render_queue_inner(bot, session, force_reconcile=True)

    # Should attempt to edit (which fails), then create a new message
    bot.edit_message_text.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    bot.pin_chat_message.assert_awaited_once_with(-100999, 200, disable_notification=True)
    upsert.assert_awaited_once()


def _patch_three_unchanged_chunks(monkeypatch) -> None:
    lines = [f"<b>{i}</b>. line" for i in range(1, 3 * topics_queue._QUEUE_MAX_LINES_PER_CHUNK + 1)]
    chunks = topics_queue._chunk_lines(lines)
    existing = [
        _make_system_message(topics_queue._queue_key(i), -100999, 10 + i, {"checksum": topics_queue.checksum(c)})
        for i, c in enumerate(chunks)
    ]
    monkeypatch.setattr(topics_queue, "_build_queue_lines", AsyncMock(return_value=lines))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue, "delete_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)
    monkeypatch.setattr(topics_queue, "_probe_counter", 0)


async def test_self_heal_probes_one_unchanged_chunk_round_robin(monkeypatch) -> None:
    """Forced pass edits a single unchanged chunk, the next pass the next one."""
    bot = AsyncMock()
    session = AsyncMock()
    _patch_three_unchanged_chunks(monkeypatch)

    await topics_queue._render_queue_inner(bot, session, force_reconcile=True)
    await topics_queue._render_queue_inner(bot, session, force_reconcile=True)

    edited = [c.kwargs["message_id"] for c in bot.edit_message_text.await_args_list]
    assert edited == [10, 11]


async def test_flood_control_propagates_and_stops_the_pass(monkeypatch) -> None:
    """TelegramRetryAfter is not swallowed per chunk — the remaining chunks wait."""
    from aiogram.exceptions import TelegramRetryAfter

    bot = AsyncMock()
    session = AsyncMock()
    _patch_three_unchanged_chunks(monkeypatch)
    # Every chunk changed: all three would be edited.
    monkeypatch.setattr(
        topics_queue, "list_system_messages_by_prefix",
        AsyncMock(return_value=[
            _make_system_message(topics_queue._queue_key(i), -100999, 10 + i, {"checksum": "old"})
            for i in range(3)
        ]),
    )
    bot.edit_message_text.side_effect = TelegramRetryAfter(
        method=MagicMock(), message="Too Many Requests", retry_after=40
    )

    try:
        await topics_queue._render_queue_inner(bot, session)
    except TelegramRetryAfter:
        pass
    else:
        raise AssertionError("TelegramRetryAfter was swallowed")

    bot.edit_message_text.assert_awaited_once()
    bot.send_message.assert_not_awaited()


# ---------------------------------------------------------------------------
# Schedule tests
# ---------------------------------------------------------------------------


async def test_empty_schedule_creates_message(monkeypatch) -> None:
    """Empty schedule → single 'В данный момент ничего не запланировано.' message is created."""
    bot = AsyncMock()
    session = AsyncMock()
    sent_msg = MagicMock()
    sent_msg.message_id = 42
    bot.send_message.return_value = sent_msg

    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=[]))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    await topics_queue._render_schedule_inner(bot, session)

    bot.send_message.assert_awaited_once()
    args = bot.send_message.call_args
    assert "В данный момент ничего не запланировано." in args.args[1]
    bot.pin_chat_message.assert_awaited_once()
    upsert.assert_awaited_once()


async def test_schedule_skips_unchanged_checksum(monkeypatch) -> None:
    """Same checksum → no Telegram API call."""
    bot = AsyncMock()
    session = AsyncMock()

    cs = topics_queue.checksum(topics_queue._build_schedule_chunks([])[0])
    existing = _make_system_message("general:schedule", -100999, 7, {"checksum": cs})

    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=[]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=[existing]))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)

    await topics_queue._render_schedule_inner(bot, session, force_reconcile=False)

    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_schedule_updates_existing_message_on_checksum_mismatch(monkeypatch) -> None:
    """Checksum mismatch → edit_message_text is called, message updated."""
    bot = AsyncMock()
    session = AsyncMock()

    existing = _make_system_message("general:schedule", -100999, 7, {"checksum": "old_cs"})

    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=["1. line"]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=[existing]))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)

    await topics_queue._render_schedule_inner(bot, session)

    bot.edit_message_text.assert_awaited_once()
    bot.send_message.assert_not_awaited()
    upsert.assert_awaited_once()


async def test_schedule_recreates_deleted_message(monkeypatch) -> None:
    """edit_message_text fails with 'message to edit not found' → message recreated."""
    bot = AsyncMock()
    session = AsyncMock()

    existing = _make_system_message("general:schedule", -100999, 99, {"checksum": "old_cs"})

    from aiogram.exceptions import TelegramAPIError
    api_error = TelegramAPIError(method=MagicMock(), message="message to edit not found")
    bot.edit_message_text.side_effect = api_error

    sent_msg = MagicMock()
    sent_msg.message_id = 200
    bot.send_message.return_value = sent_msg

    monkeypatch.setattr(topics_queue, "_build_schedule_lines", AsyncMock(return_value=["1. line"]))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=[existing]))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)

    await topics_queue._render_schedule_inner(bot, session, force_reconcile=True)

    bot.edit_message_text.assert_awaited_once()
    bot.send_message.assert_awaited_once()
    bot.pin_chat_message.assert_awaited_once_with(-100999, 200, disable_notification=True)
    upsert.assert_awaited_once()


def test_day_header_today_and_tomorrow() -> None:
    from datetime import date

    today = date(2026, 6, 15)
    assert "Сегодня, 15 июня" in topics_queue._day_header(today, today)
    assert "Завтра, 16 июня" in topics_queue._day_header(date(2026, 6, 16), today)


def test_day_header_far_date_has_weekday() -> None:
    from datetime import date

    header = topics_queue._day_header(date(2026, 6, 22), date(2026, 6, 15))
    assert "22 июня, пн" in header


def test_day_header_past_date_marked_overdue() -> None:
    from datetime import date

    header = topics_queue._day_header(date(2026, 6, 14), date(2026, 6, 15))
    assert "Просрочено, 14 июня" in header


def test_build_schedule_chunks_preserves_single_chunk_format() -> None:
    lines = ["1. line", "", "<b>── 15 июня ──</b>"]
    chunks = topics_queue._build_schedule_chunks(lines)
    assert chunks == ["📅 <b>Запланированные посты:</b>\n\n" + "\n".join(lines)]

    empty = topics_queue._build_schedule_chunks([])[0]
    assert "В данный момент ничего не запланировано." in empty


# ---------------------------------------------------------------------------
# _build_schedule_lines — dead publications block
# ---------------------------------------------------------------------------


def _make_pub(pub_id: int, sub_id: int, publish_at, *, dead_at=None, user_id: int = 7):
    sub = MagicMock()
    sub.id = sub_id
    sub.user_id = user_id
    sub.user.full_name = "Автор"
    sub.topic_media_message_ids = None
    sub.topic_card_message_id = None

    pub = MagicMock()
    pub.id = pub_id
    pub.publish_at = publish_at
    pub.dead_at = dead_at
    pub.submission = sub
    return pub


async def test_build_schedule_lines_puts_dead_publication_in_separate_block(monkeypatch) -> None:
    import datetime as dt

    live_pub = _make_pub(
        1, 10, dt.datetime(2026, 6, 15, 10, 0, tzinfo=dt.timezone.utc),
    )
    dead_pub = _make_pub(
        2, 20, dt.datetime(2026, 6, 14, 9, 0, tzinfo=dt.timezone.utc),
        dead_at=dt.datetime(2026, 6, 15, 8, 0, tzinfo=dt.timezone.utc),
    )

    pubs_result = MagicMock()
    pubs_result.scalars.return_value.all.return_value = [dead_pub, live_pub]
    topics_result = []  # no user topics → link is "—"

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[pubs_result, topics_result])
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    lines = await topics_queue._build_schedule_lines(session)
    text = "\n".join(lines)

    dead_header_idx = text.index("Не будут опубликованы")
    live_day_idx = text.index("<b>── ")
    assert dead_header_idx < live_day_idx
    assert "#20" in text
    assert "#10" in text
    # The dead publication doesn't get a day-block header of its own
    assert text.count("<b>── ") == 1


async def test_build_schedule_lines_no_dead_block_when_none_dead(monkeypatch) -> None:
    import datetime as dt

    live_pub = _make_pub(
        1, 10, dt.datetime(2026, 6, 15, 10, 0, tzinfo=dt.timezone.utc),
    )

    pubs_result = MagicMock()
    pubs_result.scalars.return_value.all.return_value = [live_pub]
    topics_result = []

    session = AsyncMock()
    session.execute = AsyncMock(side_effect=[pubs_result, topics_result])
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -1001234567890)

    lines = await topics_queue._build_schedule_lines(session)
    text = "\n".join(lines)

    assert "Не будут опубликованы" not in text


# ---------------------------------------------------------------------------
# Edit cap per pass: a mid-queue change must not redraw every chunk at once
# ---------------------------------------------------------------------------


def _patch_board(monkeypatch, old_lines: list[str], new_lines: list[str]) -> None:
    """Existing chunk rows carry the checksums of ``old_lines``; render ``new_lines``."""
    existing = [
        _make_system_message(
            topics_queue._queue_key(i), -100999, 10 + i,
            {"checksum": topics_queue.checksum(text)},
        )
        for i, text in enumerate(topics_queue._chunk_lines(old_lines))
    ]
    monkeypatch.setattr(topics_queue, "_build_queue_lines", AsyncMock(return_value=new_lines))
    monkeypatch.setattr(topics_queue, "list_system_messages_by_prefix", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue, "delete_system_message", AsyncMock())
    monkeypatch.setattr(topics_queue.config, "moderator_group_id", -100999)
    monkeypatch.setattr(topics_queue, "_probe_counter", 0)


def _numbered(sub_ids: list[int]) -> list[str]:
    return [f"<b>{i}</b>. post #{sid}" for i, sid in enumerate(sub_ids, start=1)]


async def test_mid_queue_insert_does_not_redraw_every_chunk(monkeypatch) -> None:
    """Inserting in chunk 0 of a 16-chunk board shifts every later line, yet one
    pass edits at most _QUEUE_MAX_EDITS_PER_PASS chunks and reports the rest."""
    old_ids = list(range(1000, 1480))  # 480 lines → 16 chunks
    new_ids = old_ids[:10] + [9999] + old_ids[10:]
    _patch_board(monkeypatch, _numbered(old_ids), _numbered(new_ids))
    bot = AsyncMock()

    complete = await topics_queue._render_queue_inner(bot, AsyncMock())

    assert complete is False
    edited = [c.kwargs["message_id"] for c in bot.edit_message_text.await_args_list]
    assert edited == [10 + i for i in range(topics_queue._QUEUE_MAX_EDITS_PER_PASS)]
    bot.send_message.assert_not_awaited()


async def test_capped_pass_converges_over_following_passes(monkeypatch) -> None:
    old_lines = _numbered(list(range(1000, 1480)))
    new_lines = _numbered(list(range(1000, 1010)) + [9999] + list(range(1010, 1480)))
    _patch_board(monkeypatch, old_lines, new_lines)
    rows = await topics_queue.list_system_messages_by_prefix(None, "")

    async def record(session, key, chat_id, message_id, payload):
        row = next((r for r in rows if r.key == key), None)
        if row is None:
            rows.append(_make_system_message(key, chat_id, message_id, payload))
        else:
            row.payload = payload

    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock(side_effect=record))
    bot = AsyncMock()

    passes = 0
    while not await topics_queue._render_queue_inner(bot, AsyncMock()):
        passes += 1
        assert passes < 10

    # 16 old chunks changed + 1 new chunk created (481 lines → 17 chunks).
    assert bot.edit_message_text.await_count == 16
    bot.send_message.assert_awaited_once()


async def test_small_change_renders_in_one_pass(monkeypatch) -> None:
    """Without a cascade the board behaves as before: one pass, complete."""
    ids = list(range(1000, 1480))
    old_lines = _numbered(ids)
    new_lines = old_lines[:-1] + [old_lines[-1] + " (scheduled)"]
    _patch_board(monkeypatch, old_lines, new_lines)
    bot = AsyncMock()

    assert await topics_queue._render_queue_inner(bot, AsyncMock()) is True
    assert bot.edit_message_text.await_count == 1


async def test_tick_keeps_board_dirty_after_capped_pass(monkeypatch) -> None:
    import asyncio

    monkeypatch.setattr(topics_queue, "_dirty", True)
    monkeypatch.setattr(topics_queue, "_retry_not_before", 0.0)
    monkeypatch.setattr(topics_queue, "_last_render_at", asyncio.get_running_loop().time())
    monkeypatch.setattr(topics_queue, "_render_queue_inner", AsyncMock(return_value=False))

    await topics_queue.render_queue_tick(AsyncMock(), AsyncMock())

    assert topics_queue._dirty is True
