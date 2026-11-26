"""System notification service for moderator group forum topics.

Each public ``notify_*`` function posts a silent system message
(``disable_notification=True``) to the author's forum topic thread.

All calls are best-effort: a ``TelegramAPIError`` is logged and swallowed
so that a notification failure never aborts the main moderation flow. Flood
control and network errors are retried from a background task instead.
"""

from __future__ import annotations

import asyncio
import html
from datetime import datetime
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramNetworkError, TelegramRetryAfter
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import config
from core.logging import get_logger
from core.messages import (
    TOPIC_CONTACT_FROM_MOD,
    TOPIC_CONTACT_FROM_VIEWER,
    TOPIC_NOTIFY_BANNED,
    TOPIC_NOTIFY_CAPTION_CHANGED,
    TOPIC_NOTIFY_DIRECT_FROM_MODERATOR,
    TOPIC_NOTIFY_DIRECT_FROM_VIEWER,
    TOPIC_NOTIFY_MEDIA_CHANGED,
    TOPIC_NOTIFY_PUBLISHED_BY_MOD,
    TOPIC_NOTIFY_PUBLISHED_SCHEDULED,
    TOPIC_NOTIFY_REJECTED,
    TOPIC_NOTIFY_REJECTED_SILENT,
    TOPIC_NOTIFY_RESCHEDULED,
    TOPIC_NOTIFY_SCHEDULED,
    TOPIC_NOTIFY_TAGS_CHANGED,
    TOPIC_NOTIFY_UNBANNED,
    TOPIC_NOTIFY_UNSCHEDULED,
    TOPIC_NOTIFY_VIEWER_CANCELLED,
)
from db.models import Submission, User
from db.queries import get_user_topic
from utils.diffs import caption_diff, tags_diff
from utils.formatting import user_mention

logger = get_logger(__name__)


# ── Internal helpers ───────────────────────────────────────────────

async def _get_topic_id(session: AsyncSession, sub: Submission) -> int | None:
    """Return the forum topic_id for the submission's author, or None.

    Logs a warning and returns None when no UserTopic row exists so that
    callers can skip the notification gracefully.
    """
    topic = await get_user_topic(session, sub.user_id)
    if topic is None:
        logger.warning(
            "UserTopic не найден для user_id=%d (sub #%d) — уведомление пропущено",
            sub.user_id,
            sub.id,
        )
        return None
    return topic.topic_id


# Flood control in the moderator group lasts tens of seconds; sleeping through it
# in _send would hold the moderator's handler. A throttled notification is re-sent
# from a background task instead — one at a time, so retries keep their order.
_SEND_MAX_ATTEMPTS = 4
_SEND_MAX_TOTAL_WAIT = 120
_SEND_NETWORK_RETRY_DELAY = 2
_resend_lock = asyncio.Lock()
_resend_tasks: set[asyncio.Task] = set()


def _target(topic_id: int, sub_id: int | None) -> str:
    if sub_id is None:
        return f"в тему {topic_id}"
    return f"по посту #{sub_id} в тему {topic_id}"


async def _send_once(bot: Bot, topic_id: int, text: str) -> None:
    await bot.send_message(
        chat_id=config.moderator_group_id,
        message_thread_id=topic_id,
        text=text,
        parse_mode="HTML",
        disable_notification=True,
    )


async def _send(bot: Bot, topic_id: int, text: str, *, sub_id: int | None = None) -> None:
    """Send a silent system message to a forum topic. Best-effort."""
    try:
        await _send_once(bot, topic_id, text)
    except (TelegramRetryAfter, TelegramNetworkError) as exc:
        delay = (
            exc.retry_after
            if isinstance(exc, TelegramRetryAfter)
            else _SEND_NETWORK_RETRY_DELAY
        )
        logger.info(
            "Уведомление %s отложено на %d с (%s)",
            _target(topic_id, sub_id), delay, type(exc).__name__,
        )
        task = asyncio.create_task(_resend_later(bot, topic_id, text, sub_id, delay))
        _resend_tasks.add(task)
        task.add_done_callback(_resend_tasks.discard)
    except TelegramAPIError as exc:
        logger.warning("Не удалось отправить уведомление %s: %s", _target(topic_id, sub_id), exc)


async def _resend_later(
    bot: Bot, topic_id: int, text: str, sub_id: int | None, delay: float
) -> None:
    """Retry a throttled notification within ``_SEND_MAX_TOTAL_WAIT`` seconds."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _SEND_MAX_TOTAL_WAIT
    ready_at = loop.time() + delay
    reason = ""
    async with _resend_lock:
        for attempt in range(2, _SEND_MAX_ATTEMPTS + 1):
            if ready_at > deadline:
                break
            await asyncio.sleep(max(0.0, ready_at - loop.time()))
            try:
                await _send_once(bot, topic_id, text)
            except TelegramRetryAfter as exc:
                reason = f"флуд-контроль, retry after {exc.retry_after} с"
                ready_at = loop.time() + exc.retry_after
                continue
            except TelegramNetworkError as exc:
                reason = f"сетевая ошибка: {exc}"
                ready_at = loop.time() + _SEND_NETWORK_RETRY_DELAY
                continue
            except TelegramAPIError as exc:
                logger.warning(
                    "Не удалось отправить уведомление %s: %s", _target(topic_id, sub_id), exc
                )
                return
            logger.info(
                "Уведомление %s доставлено с попытки %d", _target(topic_id, sub_id), attempt
            )
            return
    logger.warning(
        "Уведомление %s потеряно: %s (лимит %d попыток / %d с)",
        _target(topic_id, sub_id), reason or "флуд-контроль",
        _SEND_MAX_ATTEMPTS, _SEND_MAX_TOTAL_WAIT,
    )


def _format_time(dt: datetime) -> str:
    """Format a UTC datetime as a localised time string."""
    tz = ZoneInfo(config.timezone)
    return dt.astimezone(tz).strftime("%d.%m.%Y %H:%M")


async def _send_to_sub(
    bot: Bot, session: AsyncSession, sub: Submission, text: str
) -> None:
    """Send to the submission author's forum topic, if it exists."""
    topic_id = await _get_topic_id(session, sub)
    if topic_id is None:
        return
    await _send(bot, topic_id, text, sub_id=sub.id)


async def _send_to_user(
    bot: Bot,
    session: AsyncSession,
    user: User,
    text: str,
    *,
    log_missing: bool = False,
    log_name: str = "_send_to_user",
) -> None:
    """Send to the user's forum topic, if it exists."""
    topic = await get_user_topic(session, user.id)
    if topic is None:
        if log_missing:
            logger.debug(
                "%s: нет темы для user_id=%d, уведомление пропущено", log_name, user.id
            )
        return
    await _send(bot, topic.topic_id, text)


# ── Public notification functions ──────────────────────────────────

async def notify_caption_changed(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    old_caption: str | None,
    new_caption: str | None,
) -> None:
    diff = caption_diff(old_caption, new_caption)
    text = TOPIC_NOTIFY_CAPTION_CHANGED.format(
        mod=user_mention(moderator), sub_id=sub.id, diff=diff
    )
    await _send_to_sub(bot, session, sub, text)


async def notify_media_changed(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
) -> None:
    text = TOPIC_NOTIFY_MEDIA_CHANGED.format(mod=user_mention(moderator), sub_id=sub.id)
    await _send_to_sub(bot, session, sub, text)


async def notify_tags_changed(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    old_tags: list[str] | None,
    new_tags: list[str] | None,
) -> None:
    diff = tags_diff(old_tags, new_tags)
    text = TOPIC_NOTIFY_TAGS_CHANGED.format(
        mod=user_mention(moderator), sub_id=sub.id, diff=diff
    )
    await _send_to_sub(bot, session, sub, text)


async def notify_scheduled(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    publish_at_utc: datetime,
) -> None:
    text = TOPIC_NOTIFY_SCHEDULED.format(
        mod=user_mention(moderator),
        sub_id=sub.id,
        time=_format_time(publish_at_utc),
    )
    await _send_to_sub(bot, session, sub, text)


async def notify_rescheduled(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    publish_at_utc: datetime,
) -> None:
    text = TOPIC_NOTIFY_RESCHEDULED.format(
        mod=user_mention(moderator),
        sub_id=sub.id,
        time=_format_time(publish_at_utc),
    )
    await _send_to_sub(bot, session, sub, text)


async def notify_unscheduled(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
) -> None:
    text = TOPIC_NOTIFY_UNSCHEDULED.format(mod=user_mention(moderator), sub_id=sub.id)
    await _send_to_sub(bot, session, sub, text)


async def notify_published(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    *,
    by_moderator: User | None = None,
) -> None:
    if by_moderator is not None:
        text = TOPIC_NOTIFY_PUBLISHED_BY_MOD.format(
            mod=user_mention(by_moderator), sub_id=sub.id
        )
    else:
        text = TOPIC_NOTIFY_PUBLISHED_SCHEDULED.format(sub_id=sub.id)
    await _send_to_sub(bot, session, sub, text)


async def notify_rejected(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    *,
    reason: str | None,
    silent: bool,
) -> None:
    """``reason`` is HTML (``get_html_text``) — inserted as-is; callers with plain text must escape it."""
    if silent or not reason:
        text = TOPIC_NOTIFY_REJECTED_SILENT.format(mod=user_mention(moderator), sub_id=sub.id)
    else:
        text = TOPIC_NOTIFY_REJECTED.format(
            mod=user_mention(moderator),
            sub_id=sub.id,
            reason=reason,
        )
    await _send_to_sub(bot, session, sub, text)


async def notify_banned(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    reason: str,
) -> None:
    text = TOPIC_NOTIFY_BANNED.format(
        mod=user_mention(moderator),
        sub_id=sub.id,
        reason=html.escape(reason),
    )
    await _send_to_sub(bot, session, sub, text)


async def notify_unbanned(
    bot: Bot,
    session: AsyncSession,
    unbanned_user: User,
    moderator: User,
) -> None:
    """Notify about an unban. Sent to the user's forum topic, if any."""
    text = TOPIC_NOTIFY_UNBANNED.format(
        mod=user_mention(moderator),
        user=user_mention(unbanned_user),
    )
    await _send_to_user(
        bot, session, unbanned_user, text, log_missing=True, log_name="notify_unbanned"
    )


async def notify_viewer_cancelled(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
) -> None:
    text = TOPIC_NOTIFY_VIEWER_CANCELLED.format(sub_id=sub.id)
    await _send_to_sub(bot, session, sub, text)


async def notify_contact_from_moderator(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    moderator: User,
    text: str,
) -> None:
    msg = TOPIC_CONTACT_FROM_MOD.format(
        mod=user_mention(moderator),
        text=html.escape(text),
    )
    await _send_to_sub(bot, session, sub, msg)


async def notify_contact_from_viewer(
    bot: Bot,
    session: AsyncSession,
    sub: Submission,
    text: str,
) -> None:
    """``text`` is HTML (``get_html_text``) — inserted as-is; callers with plain text must escape it."""
    msg = TOPIC_CONTACT_FROM_VIEWER.format(text=text)
    await _send_to_sub(bot, session, sub, msg)


async def notify_direct_from_moderator(
    bot: Bot,
    session: AsyncSession,
    user: User,
    moderator: User,
    text: str,
) -> None:
    """Notify the author's forum topic about a direct (submission-less) moderator message."""
    msg = TOPIC_NOTIFY_DIRECT_FROM_MODERATOR.format(mod=user_mention(moderator), text=text)
    await _send_to_user(bot, session, user, msg)


async def notify_direct_from_viewer(
    bot: Bot,
    session: AsyncSession,
    user: User,
    text: str,
) -> None:
    """Notify the author's forum topic about their reply on the direct channel.

    ``text`` is HTML (``get_html_text``) — inserted as-is; callers with plain text must escape it.
    """
    msg = TOPIC_NOTIFY_DIRECT_FROM_VIEWER.format(text=text)
    await _send_to_user(bot, session, user, msg)
