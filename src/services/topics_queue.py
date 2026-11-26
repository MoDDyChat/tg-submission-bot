"""Queue board service: builds and maintains the submission queue in the General topic.

The queue is rendered as one or more pinned messages in the moderator group's General
topic, each message holding at most ``_QUEUE_MAX_LINES_PER_CHUNK`` entries.

Message IDs are tracked in ``system_messages`` under the queue prefix and schedule keys.
A checksum stored in ``payload`` enables skip-if-unchanged idempotency; the schedule
board is split into multiple messages when needed.

IMPORTANT: This service is designed for **single-process** bots only.
The ``_render_lock`` is a process-local asyncio.Lock and will not prevent
concurrent rendering across multiple processes.
"""

from __future__ import annotations

import asyncio
import html
from datetime import date, datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

import core.messages as msg
from core.config import config
from core.logging import get_logger
from core.topic_status_config import get_style
from db.models import Publication, Submission, UserTopic
from db.queries import (
    delete_system_message,
    list_system_messages_by_prefix,
)
from services.pinned_message import is_unchanged, render_pinned_message
from utils.formatting import format_author_name
from utils.render import chat_short, checksum

logger = get_logger(__name__)

_QUEUE_MAX_LINES_PER_CHUNK = 30
# Every line carries its global position, so removing a post from the middle of
# the queue changes every chunk after it. Telegram allows ~20 messages a minute
# in a group, shared by every edit there; a pass touches at most this many chunks
# and leaves the rest to the next ticks, so a full redraw spreads over minutes.
_QUEUE_MAX_EDITS_PER_PASS = 5
_QUEUE_KEY_PREFIX = "general:queue:"
_FORCE_RENDER_INTERVAL = 300  # forced self-heal, even if not dirty
_dirty: bool = False
# loop.time() — монотонные часы хоста, а не время с запуска процесса. При 0.0
# первый тик на только что загруженной машине не был бы force-рендером, поэтому
# стартовое значение сдвинуто на интервал назад: первый тик всегда с reconcile.
_last_render_at: float = -_FORCE_RENDER_INTERVAL
# Flood control ends the pass (see render_queue_tick); ticks before this moment
# are skipped so the retry_after Telegram asked for is honoured.
_retry_not_before: float = 0.0
# Self-heal probes one unchanged chunk per forced pass, round-robin: editing every
# chunk each time spent the group's shared editMessageText quota on no-op edits.
_probe_counter: int = 0
_render_lock = asyncio.Lock()

_SCHEDULE_KEY = "general:schedule"
_SCHEDULE_CHUNK_LIMIT = 4000
_SCHEDULE_MAX_AUTHOR_CHARS = 200
_schedule_render_lock = asyncio.Lock()

# Locale-independent Russian day names for the schedule board headers
_MONTHS_GENITIVE = (
    "января февраля марта апреля мая июня "
    "июля августа сентября октября ноября декабря"
).split()
_WEEKDAYS_SHORT = "пн вт ср чт пт сб вс".split()


def _topic_link(chat_short: str, topic_id: int | None, sub: Submission) -> str:
    """Build a deep link to the submission's post inside its forum topic.

    Falls back to the topic root when the card message is unknown, and to a dash
    when the user has no topic at all.
    """
    if not topic_id:
        return "—"
    message_id = None
    if sub.topic_media_message_ids:
        message_id = sub.topic_media_message_ids[0]
    elif sub.topic_card_message_id:
        message_id = sub.topic_card_message_id
    if message_id:
        url = f"https://t.me/c/{chat_short}/{topic_id}/{message_id}"
    else:
        url = f"https://t.me/c/{chat_short}/{topic_id}"
    return f"<a href='{url}'>тема</a>"


def _queue_key(idx: int) -> str:
    return f"{_QUEUE_KEY_PREFIX}{idx:02d}"


def _queue_line(
    idx: int, local_date: str, author: str, sub_id: int, link: str, status: str
) -> str:
    emoji = get_style(status).emoji
    return f"{emoji} <b>{idx}</b>. {local_date} — {author} (#{sub_id}) → {link}"


async def _build_queue_lines(session: AsyncSession) -> list[str]:
    """Build a list of formatted queue entry strings, one per active submission."""
    tz = ZoneInfo(config.timezone)
    group_id = config.moderator_group_id
    short = chat_short(group_id)

    result = await session.execute(
        select(Submission)
        .where(Submission.status.in_(["pending", "scheduled"]))
        .order_by(Submission.created_at.asc())
        .options(selectinload(Submission.user))
    )
    submissions = list(result.scalars().all())

    # Bulk-fetch user topics for formatting deep links
    user_ids = [s.user_id for s in submissions]
    topics_by_user: dict[int, int] = {}
    if user_ids:
        topic_result = await session.execute(
            select(UserTopic.user_id, UserTopic.topic_id).where(
                UserTopic.user_id.in_(user_ids)
            )
        )
        topics_by_user = {row.user_id: row.topic_id for row in topic_result}

    lines: list[str] = []
    for i, sub in enumerate(submissions, start=1):
        raw_author = (
            format_author_name(sub.user.full_name, sub.user.username)
            if sub.user
            else f"user:{sub.user_id}"
        )
        author = html.escape(raw_author)
        if sub.created_at:
            local_date = sub.created_at.astimezone(tz).strftime("%d.%m.%Y")
        else:
            local_date = "—"

        link = _topic_link(short, topics_by_user.get(sub.user_id), sub)

        lines.append(_queue_line(i, local_date, author, sub.id, link, sub.status))

    return lines


def _chunk_lines(lines: list[str]) -> list[str]:
    """Split queue lines into chunks of at most _QUEUE_MAX_LINES_PER_CHUNK.

    The first chunk gets the ``<b>Очередь постов в предложке:</b>`` header.
    An empty queue returns a single chunk with "Очередь пуста.".
    """
    if not lines:
        return ["Очередь пуста."]

    chunks: list[str] = []
    for start in range(0, len(lines), _QUEUE_MAX_LINES_PER_CHUNK):
        chunk_lines = lines[start : start + _QUEUE_MAX_LINES_PER_CHUNK]
        text = "\n".join(chunk_lines)
        if start == 0:
            text = f"<b>Очередь постов в предложке:</b>\n{text}"
        chunks.append(text)
    return chunks


async def _render_queue_inner(
    bot: Bot, session: AsyncSession, *, force_reconcile: bool = False
) -> bool:
    """Draw the queue board. ``TelegramRetryAfter`` propagates and ends the pass.

    With ``force_reconcile`` one unchanged chunk (round-robin across passes) is
    edited anyway, so a chunk message deleted in Telegram is found and recreated.

    Returns False when ``_QUEUE_MAX_EDITS_PER_PASS`` left chunks outdated.
    """
    global _probe_counter

    group_id = config.moderator_group_id
    lines = await _build_queue_lines(session)
    chunks = _chunk_lines(lines)
    existing = await list_system_messages_by_prefix(session, _QUEUE_KEY_PREFIX)
    # Close the read-only transaction before the first Telegram call below.
    await session.commit()

    probe_idx = None
    if force_reconcile:
        probe_idx = _probe_counter % len(chunks)
        _probe_counter += 1

    complete = True
    edits = 0
    for idx, chunk_text in enumerate(chunks):
        key = _queue_key(idx)
        cs = checksum(chunk_text)
        existing_row = next((r for r in existing if r.key == key), None)

        if is_unchanged(existing_row, cs) and idx != probe_idx:
            continue  # Content unchanged — skip

        if edits >= _QUEUE_MAX_EDITS_PER_PASS:
            complete = False
            break
        edits += 1

        await render_pinned_message(
            bot,
            session,
            key=key,
            existing=existing_row,
            text=chunk_text,
            payload={"checksum": cs},
            chat_id=group_id,
            what=f"очереди [{key}]",
            raise_retry_after=True,
        )

    # Delete surplus chunks (queue shrank)
    for extra_row in existing:
        idx_str = extra_row.key.removeprefix(_QUEUE_KEY_PREFIX)
        try:
            extra_idx = int(idx_str)
        except ValueError:
            continue
        if extra_idx >= len(chunks):
            try:
                await bot.delete_message(extra_row.chat_id, extra_row.message_id)
            except TelegramAPIError as e:
                err = str(e).lower()
                if "message to delete not found" not in err:
                    logger.warning(
                        "Не удалось удалить лишний чанк очереди [%s]: %s", extra_row.key, e
                    )
                    continue
            await delete_system_message(session, extra_row.key)
            await session.commit()
            logger.info("Лишний чанк очереди [%s] удалён", extra_row.key)

    return complete


async def render_queue(
    bot: Bot, session: AsyncSession, *, force_reconcile: bool = False
) -> None:
    """Update the queue board in the General topic. Best-effort, thread-safe."""
    try:
        async with _render_lock:
            if not await _render_queue_inner(
                bot, session, force_reconcile=force_reconcile
            ):
                request_queue_render()
    except Exception:
        logger.warning("Не удалось обновить очередь в General-теме", exc_info=True)


def request_queue_render() -> None:
    """Mark the queue board dirty. The render job picks it up on its next tick."""
    global _dirty
    _dirty = True


async def render_queue_tick(bot: Bot, session: AsyncSession) -> None:
    """Render the queue once when dirty, or when the self-heal interval expires."""
    global _dirty, _last_render_at

    global _retry_not_before

    try:
        async with _render_lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            if now < _retry_not_before:
                return
            force = now - _last_render_at >= _FORCE_RENDER_INTERVAL
            if not _dirty and not force:
                return

            _dirty = False
            try:
                if not await _render_queue_inner(bot, session, force_reconcile=force):
                    _dirty = True  # the rest of the chunks go out on the next ticks
            except TelegramRetryAfter as e:
                # End the pass instead of hammering the remaining chunks: keep the
                # board dirty (and a forced pass still due) for the first tick
                # after retry_after.
                _dirty = True
                _retry_not_before = loop.time() + e.retry_after
                logger.warning(
                    "Flood control при обновлении очереди, пауза %d с", e.retry_after
                )
                return
            _last_render_at = loop.time()
    except Exception:
        logger.warning("Не удалось обновить очередь в General-теме", exc_info=True)


def _day_header(day: date, today: date) -> str:
    """Human-readable day header: «Сегодня, 15 июня» / «22 июня, пн»."""
    day_str = f"{day.day} {_MONTHS_GENITIVE[day.month - 1]}"
    delta = (day - today).days
    if delta == 0:
        label = f"Сегодня, {day_str}"
    elif delta == 1:
        label = f"Завтра, {day_str}"
    elif delta < 0:
        label = f"Просрочено, {day_str}"
    else:
        label = f"{day_str}, {_WEEKDAYS_SHORT[day.weekday()]}"
    return f"<b>── {label} ──</b>"


async def _build_schedule_lines(session: AsyncSession) -> list[str]:
    """Build formatted schedule lines, grouped into day blocks with headers.

    Blocks are separated by a blank line; within a block only the time is shown,
    since the date already lives in the day header. Dead publications (``dead_at``
    set — overdue on startup, never scheduled) are pulled out into a separate
    block at the top instead of a day block, since they carry a date of their own
    and must not be confused with catching-up jobs that are about to fire.
    """
    tz = ZoneInfo(config.timezone)
    group_id = config.moderator_group_id
    short = chat_short(group_id)

    result = await session.execute(
        select(Publication)
        .options(
            selectinload(Publication.submission).selectinload(Submission.user),
        )
        .where(Publication.published_at.is_(None))
        .order_by(Publication.publish_at.asc())
    )
    publications = list(result.scalars().all())

    # Bulk-fetch user topics for formatting deep links
    user_ids = [p.submission.user_id for p in publications]
    topics_by_user: dict[int, int] = {}
    if user_ids:
        topic_result = await session.execute(
            select(UserTopic.user_id, UserTopic.topic_id).where(
                UserTopic.user_id.in_(user_ids)
            )
        )
        topics_by_user = {row.user_id: row.topic_id for row in topic_result}

    today = datetime.now(tz).date()
    dead_lines: list[str] = []
    lines: list[str] = []
    current_day: date | None = None
    for pub in publications:
        sub = pub.submission
        local_dt = pub.publish_at.astimezone(tz)
        raw_author = (
            format_author_name(sub.user.full_name, sub.user.username)
            if sub.user
            else f"user:{sub.user_id}"
        )
        # Telegram limits message length by characters; formatting width does not
        # bound combining marks, and HTML escaping can expand special characters.
        if len(raw_author) > _SCHEDULE_MAX_AUTHOR_CHARS:
            raw_author = raw_author[:_SCHEDULE_MAX_AUTHOR_CHARS] + "…"
        author = html.escape(raw_author)
        link = _topic_link(short, topics_by_user.get(sub.user_id), sub)

        if pub.dead_at is not None:
            dead_lines.append(
                msg.SCHEDULE_DEAD_LINE.format(
                    date=local_dt.strftime("%d.%m.%Y"),
                    time=local_dt.strftime("%H:%M"),
                    author=author,
                    sub_id=sub.id,
                    link=link,
                )
            )
            continue

        if local_dt.date() != current_day:
            current_day = local_dt.date()
            if lines:
                lines.append("")
            lines.append(_day_header(current_day, today))

        lines.append(
            f"<b>{local_dt.strftime('%H:%M')}</b> · {author} (#{sub.id}) → {link}"
        )

    if dead_lines:
        result_lines = [msg.SCHEDULE_DEAD_HEADER, *dead_lines, ""]
        result_lines.extend(lines)
        return result_lines

    return lines


def _schedule_key(idx: int) -> str:
    return _SCHEDULE_KEY if idx == 0 else f"{_SCHEDULE_KEY}:{idx:02d}"


def _build_schedule_chunks(lines: list[str]) -> list[str]:
    """Split schedule lines into Telegram-safe messages, preserving the old first chunk."""
    header = "📅 <b>Запланированные посты:</b>"
    if not lines:
        return [header + "\n" + "В данный момент ничего не запланировано."]

    def format_chunk(part: list[str], idx: int) -> str:
        joined = "\n".join(part)
        return f"{header}\n\n{joined}" if idx == 0 else joined

    chunks: list[str] = []
    part: list[str] = []
    for line in lines:
        candidate = part + [line]
        if len(format_chunk(candidate, len(chunks))) <= _SCHEDULE_CHUNK_LIMIT:
            part = candidate
            continue

        if not part:
            # Author names are capped before escaping, so individual schedule rows
            # fit comfortably; this protects against an unexpected oversized line.
            part = [line]
            continue

        while part and not part[-1]:
            part.pop()
        chunks.append(format_chunk(part, len(chunks)))
        part = [] if not line else [line]

    # Trim empty lines only at part boundaries: a single-part board must stay
    # byte-identical to the pre-chunking format (dead-only boards end with "").
    if chunks:
        while part and not part[0]:
            part.pop(0)
        while part and not part[-1]:
            part.pop()
    if part:
        chunks.append(format_chunk(part, len(chunks)))
    return chunks


async def _render_schedule_inner(
    bot: Bot, session: AsyncSession, *, force_reconcile: bool = False
) -> None:
    chunks = _build_schedule_chunks(await _build_schedule_lines(session))
    existing = await list_system_messages_by_prefix(session, _SCHEDULE_KEY)
    # Close the read-only transaction before the first Telegram call below.
    await session.commit()

    group_id = config.moderator_group_id
    all_rendered = True
    try:
        for idx, text in enumerate(chunks):
            key = _schedule_key(idx)
            cs = checksum(text)
            row = next((r for r in existing if r.key == key), None)
            if is_unchanged(row, cs) and not force_reconcile:
                continue
            mid = await render_pinned_message(
                bot,
                session,
                key=key,
                existing=row,
                text=text,
                payload={"checksum": cs},
                chat_id=group_id,
                what=f"расписания [{key}]",
                raise_retry_after=True,
            )
            if mid is None:
                all_rendered = False
    except TelegramRetryAfter as e:
        logger.warning(
            "Flood control при обновлении расписания (retry after %d с), "
            "обновится при следующей сверке",
            e.retry_after,
        )
        return

    if not all_rendered:
        # Keep the old surplus parts until the remaining parts are updated:
        # otherwise posts moving into them vanish from the board meanwhile.
        return

    for row in existing:
        if row.key == _SCHEDULE_KEY:
            extra_idx = 0
        else:
            try:
                extra_idx = int(row.key.removeprefix(_SCHEDULE_KEY + ":"))
            except ValueError:
                continue
        if extra_idx < len(chunks):
            continue
        try:
            await bot.delete_message(row.chat_id, row.message_id)
        except TelegramAPIError as e:
            if "message to delete not found" not in str(e).lower():
                logger.warning("Не удалось удалить лишнюю часть расписания [%s]: %s", row.key, e)
                continue
        await delete_system_message(session, row.key)
        await session.commit()
        logger.info("Лишняя часть расписания [%s] удалена", row.key)


async def render_schedule(
    bot: Bot, session: AsyncSession, *, force_reconcile: bool = False
) -> None:
    """Update the schedule board in the General topic. Best-effort, thread-safe."""
    try:
        async with _schedule_render_lock:
            await _render_schedule_inner(bot, session, force_reconcile=force_reconcile)
    except Exception:
        logger.warning(
            "Не удалось обновить борд расписания в General-теме", exc_info=True
        )
