"""Forum topic management service.

Single point of contact for moderator group forum topics. Each user gets one
dedicated topic; submission cards live inside it alongside system notifications.

Replaces the flat moderator-channel approach of services/mod_channel.py.
"""

import asyncio
import hashlib
import html
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
)
from aiogram.types import InlineKeyboardMarkup
from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from core.config import config
from core.logging import get_logger
from core.messages import (
    LEGEND_MOVED_NOTICE,
    TOPIC_CARD_DESCRIPTION_DETACHED,
    TOPIC_CARD_OUTDATED,
    TOPIC_CARD_SUGGESTED_TAGS,
    TOPIC_WELCOME_TEXT,
)
from core.topic_status_config import get_style as _get_status_style
from db.models import TERMINAL_STATUSES, EditLock, Submission, User, UserTopic
from db.session import session_factory as _session_factory
from db.queries import (
    clear_topic_card_ids,
    clear_topic_card_ids_if_unchanged,
    delete_system_message,
    enqueue_topic_title_sync,
    ensure_topic_title_sync_pending,
    get_publication_by_submission,
    get_submission,
    get_system_message,
    get_user_by_id,
    get_user_topic,
    list_cards_for_reconcile,
    mark_card_rendered,
    mark_card_rendered_if_unchanged,
    mark_topic_title_sync_applied,
    save_topic_card_ids,
    save_topic_card_ids_if_unchanged,
)
from keyboards.moderator import topic_submission_card_kb
from services.author_card import create_author_card_message
from services.tag_parsing import deserialize_suggested
from utils.media import input_media_class, send_method_name
from utils.tags import MAX_TEXT_CAPTION, format_tags_line, strip_html_for_length

logger = get_logger(__name__)

# Hint substrings returned by Telegram when a forum topic is closed
_TOPIC_CLOSED_HINTS = ("topic_closed", "topic was closed")

# Lock to serialise concurrent calls to cleanup_legacy_legend_pin (single-process guard)
_general_topic_nav_lock = asyncio.Lock()

# Only one title-outbox consumer runs per bot process. APScheduler also uses
# max_instances=1, but the lock keeps direct/test invocations serialized.
_topic_title_sync_lock = asyncio.Lock()


# ── Title helpers ──────────────────────────────────────────────────

def _build_topic_title(user: User, status_key: str) -> str:
    """Build a Telegram forum topic title.

    Format: ``[LABEL] Full Name`` (no @username).
    Trimmed to ``config.topic_title_max_length`` characters.
    """
    label = _get_status_style(status_key).label
    title = f"[{label}] - {user.full_name}"
    max_len = config.topic_title_max_length
    if len(title) > max_len:
        title = title[:max_len]
    return title


def _topic_icon_kwargs(status_key: str) -> dict:
    """Return keyword arguments for ``edit_forum_topic`` related to the topic icon.

    Returns ``{"icon_custom_emoji_id": ...}`` when a custom emoji is configured,
    otherwise an empty dict (Telegram keeps the existing icon).
    Note: ``icon_color`` can only be set on *create*, not on edit.
    """
    style = _get_status_style(status_key)
    if style.icon_custom_emoji_id:
        return {"icon_custom_emoji_id": style.icon_custom_emoji_id}
    return {}


# ── Status computation ─────────────────────────────────────────────

async def compute_topic_status_key(session: AsyncSession, user_id: int) -> str:
    """Determine the canonical status key for a user's forum topic title.

    Priority (highest first):
      EDITING  — any pending submission WITH an active lock
      NEW      — any pending submission WITHOUT an active lock
      SCHEDULED — any scheduled submission
      then terminal: PUBLISHED (if any published) > last terminal status by updated_at
    """

    # Fetch all active (non-terminal) submissions for this user
    active_result = await session.execute(
        select(Submission)
        .where(
            Submission.user_id == user_id,
            Submission.status.notin_(list(TERMINAL_STATUSES)),
        )
        .order_by(Submission.updated_at.desc())
    )
    active_subs = list(active_result.scalars().all())

    pending_ids = [str(s.id) for s in active_subs if s.status == "pending"]

    # Which pending submissions are being edited right now?
    locked_sub_str_ids: set[str] = set()
    if pending_ids:
        now = datetime.now(tz=ZoneInfo("UTC"))
        lock_result = await session.execute(
            select(EditLock.resource_id).where(
                EditLock.resource_type == "submission",
                EditLock.resource_id.in_(pending_ids),
                EditLock.expires_at > now,
            )
        )
        locked_sub_str_ids = set(lock_result.scalars().all())

    has_free_pending = any(
        sub_id not in locked_sub_str_ids for sub_id in pending_ids
    )
    has_editing = bool(locked_sub_str_ids)
    has_scheduled = any(s.status == "scheduled" for s in active_subs)

    if has_editing:
        return "editing"
    if has_free_pending:
        return "pending"
    if has_scheduled:
        return "scheduled"

    # No active submissions — check terminal ones
    terminal_result = await session.execute(
        select(Submission)
        .where(
            Submission.user_id == user_id,
            Submission.status.in_(list(TERMINAL_STATUSES)),
        )
        .order_by(Submission.updated_at.desc())
    )
    terminal_subs = list(terminal_result.scalars().all())

    if not terminal_subs:
        return "pending"  # New user, no submissions yet

    # PUBLISHED takes priority over other terminal statuses
    if any(s.status == "published" for s in terminal_subs):
        return "published"

    return terminal_subs[0].status  # Most recent terminal status


# ── Topic management ───────────────────────────────────────────────

async def ensure_user_topic(bot: Bot, session: AsyncSession, user: User) -> int:
    """Return the forum topic_id for a user, creating it if necessary.

    On creation: posts the author card as the topic's opening message and pins
    it. If that fails, falls back to the plain welcome message — the topic must
    not start empty, and ``scripts/backfill_author_cards.py`` can convert a
    welcome message into a card later.
    """
    existing = await get_user_topic(session, user.id)
    if existing is not None:
        return existing.topic_id

    # Create a new forum topic
    title = _build_topic_title(user, "pending")
    pending_style = _get_status_style("pending")
    create_kwargs: dict = {"name": title}
    if pending_style.icon_color is not None:
        create_kwargs["icon_color"] = pending_style.icon_color
    if pending_style.icon_custom_emoji_id:
        create_kwargs["icon_custom_emoji_id"] = pending_style.icon_custom_emoji_id
    try:
        topic = await bot.create_forum_topic(
            chat_id=config.moderator_group_id,
            **create_kwargs,
        )
        topic_id: int = topic.message_thread_id
    except Exception:
        logger.exception(
            "Не удалось создать тему форума для пользователя %d", user.id
        )
        raise

    # INSERT with DO NOTHING: if another coroutine already inserted while we
    # were creating the Telegram topic, we lose the race and compensate.
    insert_stmt = (
        pg_insert(UserTopic)
        .values(user_id=user.id, topic_id=topic_id, current_status_key="pending")
        .on_conflict_do_nothing(index_elements=[UserTopic.user_id])
        .returning(UserTopic.topic_id)
    )
    result = await session.execute(insert_stmt)
    inserted_id = result.scalar_one_or_none()
    if inserted_id is None:
        # Транзакцию закрываем до Telegram-вызовов: «Transaction boundary
        # invariant» (docs/architecture.md) — иначе висящая запись держит
        # блокировку строки, пока идёт сетевой вызов.
        await session.commit()
        # Another coroutine won the race — clean up the orphaned Telegram topic
        try:
            await bot.delete_forum_topic(
                chat_id=config.moderator_group_id,
                message_thread_id=topic_id,
            )
        except Exception:
            logger.warning(
                "Не удалось удалить дублирующую тему форума %d (пользователь %d)",
                topic_id, user.id,
            )
        existing_after = await get_user_topic(session, user.id)
        if existing_after is not None:
            return existing_after.topic_id
        # Extremely unlikely: row disappeared; re-raise to let caller retry
        raise RuntimeError(
            f"ensure_user_topic: race lost but no topic found for user {user.id}"
        )
    # Коммитим строку user_topics до карточки автора: карточка и pin — это
    # Telegram-вызовы, и держать под ними открытую пишущую транзакцию нельзя
    # («Transaction boundary invariant», docs/architecture.md).
    await session.commit()

    # Opening message of the topic: the author card (pinned), welcome text as fallback.
    try:
        await create_author_card_message(bot, session, user, topic_id)
    except Exception:
        logger.warning(
            "Не удалось создать карточку автора в теме %d (пользователь %d), "
            "отправляем приветствие",
            topic_id, user.id, exc_info=True,
        )
        display = f"@{user.username}" if user.username else html.escape(user.full_name)
        try:
            await bot.send_message(
                chat_id=config.moderator_group_id,
                message_thread_id=topic_id,
                text=TOPIC_WELCOME_TEXT.format(display=display),
                disable_notification=True,
            )
        except Exception:
            logger.warning(
                "Не удалось отправить приветственное сообщение в тему %d (пользователь %d)",
                topic_id, user.id,
            )

    logger.info(
        "Создана тема форума %d для пользователя %d", topic_id, user.id
    )
    return topic_id


_TITLE_EDIT_MIN_INTERVAL = 10

# Монотонный дедлайн: до него воркер не делает новых вызовов editForumTopic.
# Переждать флуд-контроль через asyncio.sleep внутри тика нельзя: тик длиной в
# retry_after (у editForumTopic это легко минуты) блокирует следующие запуски
# джобы (max_instances=1), и APScheduler на каждом интервале пишет
# "maximum number of running instances reached". Поэтому транзиентная ошибка не
# усыпляет тик, а сдвигает дедлайн — следующий тик просто выходит сразу.
_title_edit_backoff_until: float = 0.0


def _title_edit_backoff_remaining() -> float:
    """Seconds left before the next ``editForumTopic`` call is allowed."""
    return max(0.0, _title_edit_backoff_until - asyncio.get_running_loop().time())


def _defer_title_edits(seconds: float) -> None:
    """Block title edits for ``seconds`` without holding the scheduler tick."""
    global _title_edit_backoff_until
    _title_edit_backoff_until = asyncio.get_running_loop().time() + seconds


async def _edit_forum_topic_once(
    bot: Bot, topic_id: int, name: str, icon_kwargs: dict
) -> bool:
    """Send one ``edit_forum_topic`` call, never sleeping inside the tick.

    Returns ``True`` when Telegram is in the desired state, ``False`` when the
    attempt hit a transient flood/network error and was deferred (the revision
    stays pending and a later tick retries it). Non-transient errors
    (e.g. ``TelegramBadRequest``) propagate.
    """
    try:
        await bot.edit_forum_topic(
            chat_id=config.moderator_group_id,
            message_thread_id=topic_id,
            name=name,
            **icon_kwargs,
        )
        return True
    except TelegramRetryAfter as exc:
        wait_seconds = max(exc.retry_after, _TITLE_EDIT_MIN_INTERVAL)
        _defer_title_edits(wait_seconds)
        logger.info(
            "Флуд-контроль при обновлении заголовка темы %d, следующая попытка через %dс",
            topic_id, wait_seconds,
        )
        return False
    except TelegramNetworkError as exc:
        _defer_title_edits(_TITLE_EDIT_MIN_INTERVAL)
        logger.info(
            "Сетевая ошибка при обновлении заголовка темы %d: %s, следующая попытка через %dс",
            topic_id, exc, _TITLE_EDIT_MIN_INTERVAL,
        )
        return False
    except TelegramBadRequest as exc:
        if "TOPIC_NOT_MODIFIED" in str(exc):
            # Название/иконка уже соответствуют цели — Telegram и так в нужном
            # состоянии, считаем успехом, чтобы вызывающий синхронизировал БД.
            return True
        raise


async def request_topic_title_sync(session: AsyncSession, user_id: int) -> None:
    """Transactionally enqueue a new desired title revision for ``user_id``.

    No Telegram request is made here. The revision commits or rolls back with
    the domain change that requested it, eliminating DB/API split-brain writes.
    """
    await enqueue_topic_title_sync(session, user_id)


@dataclass(frozen=True)
class _ClaimedTitleRevision:
    """A title revision captured from the DB, ready to be sent to Telegram."""

    user_id: int
    topic_id: int
    requested_version: int
    previous_status_key: str
    status_key: str
    title: str
    icon_kwargs: dict


async def _claim_next_title_revision(
    session_factory: async_sessionmaker[AsyncSession],
) -> _ClaimedTitleRevision | None:
    """Drain no-op revisions and return the first one that needs an API call.

    Runs in its own short transaction that is committed before returning: the
    Telegram request must never happen while ``user_topics`` rows are locked.
    """
    async with session_factory() as session:
        claimed: _ClaimedTitleRevision | None = None
        while True:
            result = await session.execute(
                select(User, UserTopic)
                .join(UserTopic, UserTopic.user_id == User.id)
                .where(
                    UserTopic.title_sync_version
                    > UserTopic.title_applied_version
                )
                .order_by(UserTopic.updated_at, UserTopic.user_id)
                .limit(1)
                # Строка уже в identity map с прошлого прохода: без перечитывания
                # версия, закоммиченная конкурентом между проходами, не видна,
                # mark() становится no-op и цикл крутится вечно, держа лок строки.
                .execution_options(populate_existing=True)
            )
            row = result.first()
            if row is None:
                break

            user, topic = row
            requested_version = topic.title_sync_version
            new_status_key = await compute_topic_status_key(session, user.id)

            force_sync = (
                topic.title_force_sync_version
                > topic.title_applied_version
            )
            if new_status_key == topic.current_status_key and not force_sync:
                await mark_topic_title_sync_applied(
                    session, user.id, requested_version, new_status_key
                )
                continue

            claimed = _ClaimedTitleRevision(
                user_id=user.id,
                topic_id=topic.topic_id,
                requested_version=requested_version,
                previous_status_key=topic.current_status_key,
                status_key=new_status_key,
                title=_build_topic_title(user, new_status_key),
                icon_kwargs=_topic_icon_kwargs(new_status_key),
            )
            break

        await session.commit()
        return claimed


async def process_next_topic_title_sync(
    bot: Bot, session_factory: async_sessionmaker[AsyncSession]
) -> bool:
    """Drain no-op revisions and apply at most one Telegram title edit.

    Split into three phases — claim, call, record — each DB phase in its own
    short transaction, so no row lock is ever held across the Telegram request
    or its retry sleeps. A revision stays pending until the API call succeeds,
    and a newer revision queued mid-flight is left for the next pass because
    ``mark_topic_title_sync_applied`` only advances to the captured version.

    A tick never waits: if the previous one is still running or a transient
    error deferred the next call, it returns immediately instead of piling up
    behind ``max_instances=1``.

    Returns ``True`` when a Telegram edit was applied, otherwise ``False``.
    """
    if _topic_title_sync_lock.locked():
        return False

    async with _topic_title_sync_lock:
        remaining = _title_edit_backoff_remaining()
        if remaining > 0:
            logger.debug(
                "Синхронизация заголовков тем отложена ещё на %.0fс", remaining
            )
            return False

        claimed = await _claim_next_title_revision(session_factory)
        if claimed is None:
            return False

        try:
            applied = await _edit_forum_topic_once(
                bot, claimed.topic_id, claimed.title, claimed.icon_kwargs
            )
        except Exception:
            # Ревизия остаётся pending; дедлайн не даёт долбить Telegram
            # ошибочным запросом чаще раза в _TITLE_EDIT_MIN_INTERVAL.
            _defer_title_edits(_TITLE_EDIT_MIN_INTERVAL)
            logger.warning(
                "Не удалось применить revision=%d заголовка темы %d "
                "для пользователя %d",
                claimed.requested_version,
                claimed.topic_id,
                claimed.user_id,
                exc_info=True,
            )
            return False

        if not applied:
            return False

        async with session_factory() as session:
            await mark_topic_title_sync_applied(
                session,
                claimed.user_id,
                claimed.requested_version,
                claimed.status_key,
            )
            await session.commit()

        logger.debug(
            "Заголовок темы %d синхронизирован: %s → %s (revision=%d)",
            claimed.topic_id,
            claimed.previous_status_key,
            claimed.status_key,
            claimed.requested_version,
        )
        return True


async def reconcile_topic_titles(
    session: AsyncSession,
) -> int:
    """Queue DB-detectable title drift without calling Telegram directly.

    Existing pending revisions are not incremented again, so repeated scans do
    not create an ever-growing backlog. Returns the number of drifted rows.
    """
    result = await session.execute(
        select(User).join(UserTopic, UserTopic.user_id == User.id).order_by(User.id)
    )
    users = list(result.scalars().all())

    corrected = 0
    for user in users:
        topic = await get_user_topic(session, user.id)
        if topic is None:
            continue
        computed = await compute_topic_status_key(session, user.id)

        if computed != topic.current_status_key:
            await ensure_topic_title_sync_pending(session, user.id)
            corrected += 1

    if corrected:
        logger.info(
            "Reconcile заголовков тем: исправлено %d из %d", corrected, len(users)
        )
    return corrected


# ── Card formatting ────────────────────────────────────────────────

# Headroom for the header lines that change with state ("Редактирует",
# "Публикация", a different status label): the detach decision must not flip
# when a lock is taken or the post is scheduled.
_CARD_LAYOUT_RESERVE = 256


async def _resolve_card_lock_owner(
    session: AsyncSession, submission: Submission
) -> User | None:
    """Return the moderator currently holding the edit lock on ``submission``.

    The card must never be rendered from a caller-supplied guess: a handler that
    forgets to pass the owner would repaint a locked post as free (status
    "НОВОЕ" + an active Edit button) while another moderator is still working on
    it. Reading the lock here keeps the card and ``edit_locks`` in one source of
    truth.
    """
    if submission.status in TERMINAL_STATUSES:
        return None

    now = datetime.now(tz=ZoneInfo("UTC"))
    result = await session.execute(
        select(EditLock.moderator_id).where(
            EditLock.resource_type == "submission",
            EditLock.resource_id == str(submission.id),
            EditLock.expires_at > now,
        )
    )
    owner_id = result.scalar_one_or_none()
    if owner_id is None:
        return None
    return await get_user_by_id(session, owner_id)


def _card_render_hash(
    text: str,
    kb: InlineKeyboardMarkup | None,
    description: str | None = None,
) -> str:
    """Digest the exact card payload sent to Telegram (text + keyboard).

    ``description`` is only passed for a card whose caption lives in a separate
    message: the stub inside the card never changes when the caption does, so
    without it an edited caption would not register as drift. ``None`` keeps the
    old digest shape, so hashes stored before the split stay valid.
    """
    buttons = [
        [(btn.text or "", btn.url or "", btn.callback_data or "") for btn in row]
        for row in (kb.inline_keyboard if kb else [])
    ]
    payload = json.dumps(
        [text, buttons] if description is None else [text, buttons, description],
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _media_loaded(submission: Submission) -> bool:
    """Is ``submission.media`` safe to read without a lazy-load round-trip?"""
    try:
        state = sa_inspect(submission)
    except Exception:
        return False
    return "media" not in state.unloaded


async def _ensure_media_loaded(session: AsyncSession, submission: Submission) -> None:
    """Load a lazily-mapped ``media`` collection before a layout decision.

    Reconcile and the deferred repaint read submissions without ``selectinload``
    (``list_cards_for_reconcile`` / ``get_submission``); touching ``.media`` there
    would raise ``MissingGreenlet`` and, in reconcile, abort the whole pass.
    """
    if submission.id is None or _media_loaded(submission):
        return
    try:
        await session.refresh(submission, ["media"])
    except Exception:
        logger.warning(
            "Не удалось загрузить медиа поста #%s для раскладки карточки",
            submission.id, exc_info=True,
        )


def _submission_has_media(submission: Submission) -> bool:
    """Whether the submission carries media; never lazy-loads it."""
    try:
        state = sa_inspect(submission)
    except Exception:
        # Plain test doubles predate the split: keep them on the inline layout.
        return True
    if "media" not in state.unloaded:
        return bool(submission.media)
    # Relationship unloaded and the load failed: a detached description is the
    # only thing that ever lives in topic_media_message_ids without media.
    return not bool(getattr(submission, "topic_media_message_ids", None))


def _description_detached(submission: Submission) -> bool:
    """Current saved layout: a text-only post whose caption is a separate message."""
    return not _submission_has_media(submission) and bool(
        submission.topic_media_message_ids
    )


def _should_detach_description(submission: Submission) -> bool:
    """Would the caption blow the text limit if kept inside the card?

    Only text-only posts can outgrow a card: media captions are capped at
    ``MAX_MEDIA_CAPTION`` and never reach the card in full.
    """
    if _submission_has_media(submission) or not submission.caption:
        return False
    inline = _format_topic_card_text(submission, detached=False)
    return (
        len(strip_html_for_length(inline)) > MAX_TEXT_CAPTION - _CARD_LAYOUT_RESERVE
    )


async def _render_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
    *,
    detached: bool | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Build the current target text + keyboard for a submission card.

    Single rendering path for posting, updating, probing and reconciling, so a
    card's stored hash is always comparable with what a later pass computes.
    ``detached=None`` follows the saved layout; callers that are about to change
    it pass the target layout explicitly.
    """
    await _ensure_media_loaded(session, submission)
    pub = await get_publication_by_submission(session, submission.id)
    publish_at = pub.publish_at if pub else None
    lock_owner = await _resolve_card_lock_owner(session, submission)

    text = _format_topic_card_text(
        submission,
        lock_owner=lock_owner,
        publish_at=publish_at,
        detached=detached,
    )
    kb = topic_submission_card_kb(
        submission.id,
        submission.status,
        # "" still means locked (kb falls back to a generic label); only None
        # means free — a moderator without a username must not unlock the card.
        locked_by=(lock_owner.username or "") if lock_owner else None,
        bot_username=(await bot.me()).username or "",
    )
    return text, kb


def _format_suggested_line(suggested_tags: list[dict]) -> str:
    """Format author-suggested tags.

    Exact match → canonical ``'#Tag'``; fuzzy guess → ``'#raw(≈#Tag)'`` so a moderator
    can tell an author's own tag from the bot's guess; no match → ``'#raw(?)'``.
    """
    parts = []
    for item in deserialize_suggested(suggested_tags):
        if item.tag and item.exact:
            parts.append(f"#{html.escape(item.tag)}")
        elif item.tag:
            parts.append(f"#{html.escape(item.raw)}(≈#{html.escape(item.tag)})")
        else:
            parts.append(f"#{html.escape(item.raw)}(?)")
    return " | ".join(parts)


def _format_topic_card_text(
    submission: Submission,
    *,
    lock_owner: User | None = None,
    publish_at: datetime | None = None,
    detached: bool | None = None,
) -> str:
    """Format the text card for a submission inside a forum topic.

    ``detached`` selects the layout; ``None`` follows the one saved on the
    submission, so a repaint reproduces what is actually in the topic.
    """
    sub = submission
    if detached is None:
        detached = _description_detached(sub)
    style = _get_status_style(sub.status)
    emoji = style.emoji
    label = style.label.capitalize()
    tz = ZoneInfo(config.timezone)

    lines: list[str] = []

    if lock_owner is not None:
        lock_display = f"@{lock_owner.username}" if lock_owner.username else html.escape(lock_owner.full_name)
        lines.append(f"✏️ <b>Редактирует:</b> {lock_display}")
        lines.append("")

    lines.append(f"{emoji} <b>Пост #{sub.id}</b>")
    lines.append(f"<b>Статус:</b> {label}")

    if publish_at is not None:
        local_time = publish_at.astimezone(tz)
        lines.append(f"<b>Публикация:</b> {local_time.strftime('%d.%m.%Y %H:%M')}")

    if sub.tags:
        lines.append(f"<b>Теги:</b> {format_tags_line(sub.tags)}")
    elif sub.suggested_tags:
        lines.append(
            TOPIC_CARD_SUGGESTED_TAGS.format(tags=_format_suggested_line(sub.suggested_tags))
        )

    if sub.caption:
        if detached:
            lines.append("\n" + TOPIC_CARD_DESCRIPTION_DETACHED)
        else:
            lines.append(f"\n<b>Описание:</b>\n{sub.caption}")

    return "\n".join(lines)


# ── Submission card operations ─────────────────────────────────────

async def delete_delivered_card_messages(
    bot: Bot,
    message_ids: list[int],
    submission_id: int,
) -> None:
    """Best-effort delete an already delivered card block (media and/or card).

    Used as compensation when Telegram delivery succeeded but the DB never
    learned the IDs: the messages live in the topic with NULL in the DB, so the
    recovery job would repost and duplicate them. Never raises — a failed
    delete is logged and the caller keeps handling the original error.
    """
    for message_id in message_ids:
        try:
            await bot.delete_message(config.moderator_group_id, message_id)
        except Exception:
            logger.warning(
                "Не удалось удалить доставленное сообщение %d поста #%d",
                message_id, submission_id,
            )


async def _rollback_quietly(session: AsyncSession, submission_id: int) -> None:
    """Roll back a failed write, never raising over the original error.

    Called *before* any compensating Telegram request: while the transaction is
    open the submission row stays locked, and a delete that hangs on the network
    would hold that lock — exactly the failure mode the card path avoids.
    """
    try:
        await session.rollback()
    except Exception:
        logger.warning("Не удалось откатить транзакцию поста #%d", submission_id, exc_info=True)


async def _card_ids_committed(
    session: AsyncSession,
    submission_id: int,
    message_ids: list[int],
) -> bool:
    """Did the failed commit actually land? Re-read the row after the rollback.

    A commit exception is ambiguous: the server may have committed while the
    client lost the response. The rollback ended the old transaction, so this
    read sees the committed state. If the read itself fails we report "not
    committed" — an untracked live block nobody cleans up is worse than a card
    the recovery pass can repost.
    """
    try:
        fresh = await get_submission(session, submission_id)
        return fresh is not None and fresh.topic_card_message_id in message_ids
    except Exception:
        logger.warning(
            "Не удалось перечитать пост #%d после сбоя коммита", submission_id, exc_info=True
        )
        return False


async def commit_or_delete_delivered(
    session: AsyncSession,
    bot: Bot,
    message_ids: list[int],
    submission_id: int,
) -> None:
    """Commit just-recorded card IDs, undoing the delivery if the commit fails.

    Single entry point for every delivery path (intake, recovery, moderator
    repost): Telegram already holds the block, so a rollback that loses its IDs
    would leave a live message the DB knows nothing about and the recovery job
    would post a duplicate. Re-raises the commit error.
    """
    try:
        await session.commit()
    except Exception:
        await _rollback_quietly(session, submission_id)
        if await _card_ids_committed(session, submission_id, message_ids):
            logger.warning(
                "Коммит карточки поста #%d всё же прошёл, блок оставляем", submission_id
            )
            raise
        await delete_delivered_card_messages(bot, message_ids, submission_id)
        raise


async def post_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
) -> tuple[list[int], int]:
    """Post submission media (if any) + text card to the user's forum topic.

    Returns ``(media_message_ids, card_message_id)``.
    Saves IDs to ``submission.topic_*`` columns via query.
    """
    topic_id = await ensure_user_topic(bot, session, submission.user)
    group_id = config.moderator_group_id
    media_ids: list[int] = []

    # Render before the first media send: rendering reads the DB and calls
    # bot.me(), and a failure there after media had already landed would leave
    # untracked messages in the topic outside any compensation path.
    await _ensure_media_loaded(session, submission)
    detach_description = _should_detach_description(submission)
    text, kb = await _render_submission_card(
        bot, session, submission, detached=detach_description
    )

    media_list = submission.media or []
    if media_list:
        try:
            if len(media_list) == 1:
                m = media_list[0]
                send_fn = getattr(bot, send_method_name(m.media_type))
                sent = await send_fn(
                    group_id,
                    m.file_id,
                    message_thread_id=topic_id,
                    disable_notification=True,
                )
                media_ids.append(sent.message_id)
            else:
                group = [
                    input_media_class(item.media_type)(media=item.file_id)
                    for item in media_list
                ]
                sent_group = await bot.send_media_group(
                    group_id,
                    group,
                    message_thread_id=topic_id,
                    disable_notification=True,
                )
                media_ids.extend(m.message_id for m in sent_group)
        except Exception:
            logger.exception(
                "Не удалось отправить медиа поста #%d в тему %d",
                submission.id, topic_id,
            )
            raise

    if detach_description:
        # The caption never fits the card: send it as its own message first and
        # record its ID in topic_media_message_ids (a text post has no media of
        # its own). Every compensation below deletes media_ids, so this message
        # is covered too.
        try:
            desc_msg = await bot.send_message(
                chat_id=group_id,
                message_thread_id=topic_id,
                text=submission.caption,
                disable_notification=True,
            )
        except Exception:
            logger.exception(
                "Не удалось отправить описание поста #%d в тему %d",
                submission.id, topic_id,
            )
            await delete_delivered_card_messages(bot, media_ids, submission.id)
            raise
        media_ids.append(desc_msg.message_id)

    try:
        card_msg = await bot.send_message(
            chat_id=group_id,
            message_thread_id=topic_id,
            text=text,
            reply_markup=kb,
            disable_notification=True,
        )
    except TelegramBadRequest as e:
        if _is_topic_closed(e):
            logger.error(
                "Тема форума %d закрыта при отправке карточки поста #%d, пытаемся открыть",
                topic_id, submission.id,
            )
            if await _try_reopen_topic(bot, topic_id):
                try:
                    card_msg = await bot.send_message(
                        chat_id=group_id,
                        message_thread_id=topic_id,
                        text=text,
                        reply_markup=kb,
                        disable_notification=True,
                    )
                except Exception:
                    await delete_delivered_card_messages(bot, media_ids, submission.id)
                    raise
            else:
                await delete_delivered_card_messages(bot, media_ids, submission.id)
                raise
        else:
            logger.exception(
                "Не удалось отправить карточку поста #%d в тему %d",
                submission.id, topic_id,
            )
            await delete_delivered_card_messages(bot, media_ids, submission.id)
            raise
    except Exception:
        logger.exception(
            "Не удалось отправить карточку поста #%d в тему %d",
            submission.id, topic_id,
        )
        await delete_delivered_card_messages(bot, media_ids, submission.id)
        raise

    try:
        await save_topic_card_ids(session, submission.id, media_ids, card_msg.message_id)
        await mark_card_rendered(
            session,
            submission.id,
            _card_render_hash(
                text, kb, submission.caption if detach_description else None
            ),
        )
    except Exception:
        # The block is live in Telegram but the DB will not remember it (the
        # caller's transaction rolls back), so drop it — otherwise recovery
        # reposts a duplicate. Roll back first: the failed write may already hold
        # the submission row lock, and the deletes below are network calls.
        # The caller compensates the same way if its own commit fails after we
        # return.
        await _rollback_quietly(session, submission.id)
        await delete_delivered_card_messages(
            bot, [*media_ids, card_msg.message_id], submission.id
        )
        raise
    logger.info(
        "Карточка поста #%d размещена в теме %d (медиа: %d шт.)",
        submission.id, topic_id, len(media_ids),
    )
    return media_ids, card_msg.message_id


async def repost_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
) -> tuple[list[int], int]:
    """Delete the submission's existing media+card block in its topic and re-post it.

    Used after a moderator changes the media composition: a Telegram media group
    cannot change its item count in place, so the whole block is re-sent. Side
    effect: the block moves to the bottom of the topic. *submission* must be loaded
    with a fresh `.media` relationship.
    """
    await delete_submission_card(bot, session, submission)
    await session.commit()
    return await post_submission_card(bot, session, submission)


_CARD_GONE_HINTS = ("message to edit not found", "message_id_invalid")


def _is_topic_closed(exc: Exception) -> bool:
    """Return True if the exception indicates the forum topic is closed."""
    return any(hint in str(exc).lower() for hint in _TOPIC_CLOSED_HINTS)


async def _try_reopen_topic(bot: Bot, topic_id: int) -> bool:
    """Attempt to reopen a closed forum topic. Returns True if successful."""
    try:
        await bot.reopen_forum_topic(
            chat_id=config.moderator_group_id,
            message_thread_id=topic_id,
        )
        logger.info("Тема форума %d повторно открыта", topic_id)
        return True
    except Exception:
        logger.error(
            "Не удалось повторно открыть тему форума %d",
            topic_id,
            exc_info=True,
        )
        return False


async def _mark_rendered_if(
    session: AsyncSession,
    sub_id: int,
    ok: bool,
    text: str,
    kb: InlineKeyboardMarkup | None,
    hash_description: str | None,
) -> None:
    """Record the card hash only when the render fully reached its target."""
    if ok:
        await mark_card_rendered(
            session, sub_id, _card_render_hash(text, kb, hash_description)
        )


async def _reopen_and_reedit(
    bot: Bot,
    topic_id: int,
    message_id: int,
    text: str,
    kb: InlineKeyboardMarkup | None,
    *,
    redo_description: Callable[[], Awaitable[bool]] | None = None,
) -> bool | None:
    """Reopen a closed topic and retry the card edit.

    Returns the description-edit outcome on success, ``None`` when the card was
    not updated (the topic could not be reopened or the repeat edit failed).
    """
    if not await _try_reopen_topic(bot, topic_id):
        return None
    try:
        desc_ok = await redo_description() if redo_description else True
        await bot.edit_message_text(
            text=text,
            chat_id=config.moderator_group_id,
            message_id=message_id,
            reply_markup=kb,
        )
    except Exception:
        return None
    return desc_ok


_CARD_EDIT_MAX_ATTEMPTS = 3
_CARD_EDIT_MAX_WAIT = 30


async def _edit_card_with_retry(
    bot: Bot,
    message_id: int,
    text: str,
    reply_markup: InlineKeyboardMarkup | None,
    *,
    sub_id: int,
) -> None:
    """Edit a submission card, retrying transient flood/network errors.

    Short waits are slept through inline. A ``TelegramRetryAfter`` longer than
    ``_CARD_EDIT_MAX_WAIT`` propagates at once: callers hand the card to
    ``_defer_card_repaint`` instead of holding a handler for the whole ban.

    Returns normally when the card already carries the target content
    ("message is not modified"). Other ``TelegramBadRequest`` errors and a final
    failed retry propagate to the caller.
    """
    for attempt in range(1, _CARD_EDIT_MAX_ATTEMPTS + 1):
        try:
            await bot.edit_message_text(
                text=text,
                chat_id=config.moderator_group_id,
                message_id=message_id,
                reply_markup=reply_markup,
            )
            return
        except TelegramBadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return  # Already at the target content — success
            raise
        except (TelegramRetryAfter, TelegramNetworkError) as exc:
            wait_seconds = (
                min(exc.retry_after, _CARD_EDIT_MAX_WAIT)
                if isinstance(exc, TelegramRetryAfter)
                else 2
            )
            if attempt == _CARD_EDIT_MAX_ATTEMPTS or (
                isinstance(exc, TelegramRetryAfter)
                and exc.retry_after > _CARD_EDIT_MAX_WAIT
            ):
                raise
            logger.info(
                "Не удалось отредактировать карточку поста #%d (%s), "
                "retry через %dс (попытка %d/%d)",
                sub_id, type(exc).__name__, wait_seconds,
                attempt, _CARD_EDIT_MAX_ATTEMPTS,
            )
            await asyncio.sleep(wait_seconds)


async def probe_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
) -> bool:
    """Check if a submission's topic card is reachable and refresh it.

    Returns True  — card exists (updated or content unchanged).
    Returns False — message is confirmed gone.
    Re-raises TelegramRetryAfter and other non-404 errors so callers can
    distinguish flood control from genuine missing cards.
    """
    text, kb = await _render_submission_card(bot, session, submission)
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=config.moderator_group_id,
            message_id=submission.topic_card_message_id,
            reply_markup=kb,
        )
        await mark_card_rendered(session, submission.id, _card_render_hash(text, kb))
        return True
    except TelegramBadRequest as e:
        err = str(e).lower()
        if "message is not modified" in err:
            await mark_card_rendered(session, submission.id, _card_render_hash(text, kb))
            return True
        if any(hint in err for hint in _CARD_GONE_HINTS):
            return False
        raise  # TOPIC_CLOSED and other non-404 errors — let caller decide
    # TelegramRetryAfter propagates naturally


async def _edit_description_message(
    bot: Bot,
    message_id: int,
    text: str,
    *,
    sub_id: int,
) -> bool:
    """Edit a detached description message. ``False`` means "not updated".

    ``message is not modified`` counts as success. A missing message also
    returns ``False``: reconcile knows how to re-send it, the card-update path
    leaves that to reconcile, and finalize simply skips the hash. Other errors
    are logged and swallowed — a description failure must never break the card
    update. ``_apply_description_repair`` is the strict variant used by
    reconcile, where unexpected errors propagate.
    """
    try:
        await bot.edit_message_text(
            text=text,
            chat_id=config.moderator_group_id,
            message_id=message_id,
        )
        return True
    except TelegramBadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return True
        logger.warning(
            "Не удалось обновить описание поста #%d (сообщение %d)",
            sub_id, message_id, exc_info=True,
        )
        return False
    except Exception:
        logger.warning(
            "Не удалось обновить описание поста #%d (сообщение %d)",
            sub_id, message_id, exc_info=True,
        )
        return False


async def _persist_layout_switch(
    session: AsyncSession,
    submission: Submission,
    new_ids: list[int],
    changed: bool,
) -> None:
    """Record a caption-layout switch after every Telegram call is done."""
    if not changed:
        return
    try:
        await save_topic_card_ids(
            session, submission.id, new_ids, submission.topic_card_message_id
        )
    except Exception:
        logger.warning(
            "Не удалось сохранить раскладку карточки поста #%d",
            submission.id, exc_info=True,
        )
        return
    submission.topic_media_message_ids = new_ids


async def update_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
) -> bool:
    """Edit the text card of a submission in the forum topic. Best-effort.

    The lock indicator is derived from ``edit_locks``, not from the caller, so
    every repaint agrees with the actual lock state.

    A caption edit can cross the card length limit in either direction, which
    switches the layout: the caption moves to (or back from) its own message.
    All Telegram calls happen first; new IDs are written only afterwards,
    because the caller's transaction is already committed and a write before
    the network calls would hold the submission row lock across them
    (docs/architecture.md).
    """
    if submission.topic_card_message_id is None:
        return True

    existing_topic = await get_user_topic(session, submission.user_id)
    if existing_topic is None:
        return True

    await _ensure_media_loaded(session, submission)

    want = _should_detach_description(submission)
    have = _description_detached(submission)
    old_ids = list(submission.topic_media_message_ids or [])
    new_ids = old_ids
    layout_changed = False
    desc_ok = True
    # Rendered up front for the split: once the description message is sent,
    # a failing DB read or bot.me() would leave it in the topic with no ID.
    prerendered: dict[bool, tuple[str, InlineKeyboardMarkup]] | None = None

    if want and not have:
        prerendered = {
            True: await _render_submission_card(bot, session, submission, detached=True),
            False: await _render_submission_card(bot, session, submission, detached=False),
        }
        try:
            desc_msg = await bot.send_message(
                chat_id=config.moderator_group_id,
                message_thread_id=existing_topic.topic_id,
                text=submission.caption,
                disable_notification=True,
            )
            new_ids = [desc_msg.message_id]
            layout_changed = True
        except Exception:
            logger.warning(
                "Не удалось отправить описание поста #%d отдельным сообщением",
                submission.id, exc_info=True,
            )
            desc_ok = False
    elif have and not want:
        # The caption fits the card again: drop the now redundant message.
        # Best-effort — a leftover message is not worth failing the card update.
        for msg_id in old_ids:
            try:
                await bot.delete_message(config.moderator_group_id, msg_id)
            except Exception:
                logger.warning(
                    "Не удалось удалить отдельное описание поста #%d (сообщение %d)",
                    submission.id, msg_id, exc_info=True,
                )
        new_ids = []
        layout_changed = True
    elif want and have:
        if old_ids:
            desc_ok = await _edit_description_message(
                bot, old_ids[0], submission.caption, sub_id=submission.id
            )

    # Target layout: a failed description send keeps the previous inline one;
    # an in-place description failure keeps the detached layout it already has.
    detached = desc_ok if (want and not have) else (want and have)

    if prerendered is not None:
        text, kb = prerendered[detached]
    else:
        text, kb = await _render_submission_card(
            bot, session, submission, detached=detached
        )
    hash_description = submission.caption if detached else None

    try:
        await _edit_card_with_retry(
            bot, submission.topic_card_message_id, text, kb, sub_id=submission.id
        )
    except TelegramBadRequest as e:
        if _is_topic_closed(e):
            logger.error(
                "Тема форума закрыта при обновлении карточки поста #%d, пытаемся открыть",
                submission.id,
            )
            desc_after = await _reopen_and_reedit(
                bot,
                existing_topic.topic_id,
                submission.topic_card_message_id,
                text,
                kb,
            )
            await _persist_layout_switch(session, submission, new_ids, layout_changed)
            if desc_after is None:
                return False
            # The hash covers the caption only when the description edit that
            # this render started with succeeded — not the redo above.
            await _mark_rendered_if(
                session, submission.id, desc_ok, text, kb, hash_description
            )
            return True
        logger.warning(
            "Не удалось обновить карточку поста #%d в теме",
            submission.id,
            exc_info=True,
        )
        await _persist_layout_switch(session, submission, new_ids, layout_changed)
        return False
    except TelegramRetryAfter as exc:
        _defer_card_repaint(bot, submission.id, exc.retry_after)
        await _persist_layout_switch(session, submission, new_ids, layout_changed)
        return False
    except Exception:
        logger.warning(
            "Не удалось обновить карточку поста #%d в теме",
            submission.id,
            exc_info=True,
        )
        await _persist_layout_switch(session, submission, new_ids, layout_changed)
        return False

    await _persist_layout_switch(session, submission, new_ids, layout_changed)
    # The hash covers the caption only for the detached layout, and only when
    # the description message really reached its target: otherwise reconcile
    # must see the card as drifted and repeat both steps.
    await _mark_rendered_if(
        session, submission.id, desc_ok, text, kb, hash_description
    )
    return True


async def finalize_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
) -> bool:
    """Remove the keyboard from a submission card (finalize to terminal state). Best-effort."""
    if submission.topic_card_message_id is None:
        return True

    await _ensure_media_loaded(session, submission)
    pub = await get_publication_by_submission(session, submission.id)
    publish_at = pub.publish_at if pub else None

    detached = _description_detached(submission)
    text = _format_topic_card_text(
        submission, publish_at=publish_at, detached=detached
    )
    hash_description = submission.caption if detached else None
    description_ids = submission.topic_media_message_ids or []
    desc_id = description_ids[0] if detached and description_ids else None

    async def _update_description() -> bool:
        if desc_id is None or not submission.caption:
            return True
        return await _edit_description_message(
            bot, desc_id, submission.caption, sub_id=submission.id
        )

    desc_ok = await _update_description()
    try:
        await _edit_card_with_retry(
            bot, submission.topic_card_message_id, text, None, sub_id=submission.id
        )
    except TelegramBadRequest as e:
        if _is_topic_closed(e):
            logger.error(
                "Тема форума закрыта при финализации карточки поста #%d, пытаемся открыть",
                submission.id,
            )
            existing_topic = await get_user_topic(session, submission.user_id)
            if existing_topic is None:
                return False
            res = await _reopen_and_reedit(
                bot,
                existing_topic.topic_id,
                submission.topic_card_message_id,
                text,
                None,
                redo_description=_update_description,
            )
            if res is None:
                return False
            await _mark_rendered_if(
                session, submission.id, res, text, None, hash_description
            )
            return True
        logger.warning(
            "Не удалось финализировать карточку поста #%d",
            submission.id,
            exc_info=True,
        )
        return False
    except TelegramRetryAfter as exc:
        _defer_card_repaint(bot, submission.id, exc.retry_after)
        return False
    except Exception:
        logger.warning(
            "Не удалось финализировать карточку поста #%d",
            submission.id,
            exc_info=True,
        )
        return False

    # A terminal card renders with an empty keyboard, which hashes the same as
    # the ``None`` markup sent here — so reconcile sees no drift afterwards.
    # With a detached description the hash also covers the caption, which is
    # only valid once the description edit went through; otherwise leave the old
    # hash for reconcile to repair both messages.
    await _mark_rendered_if(
        session, submission.id, desc_ok, text, None, hash_description
    )
    return True


_CARD_RECONCILE_MAX_REPAIRS = 5
_CARD_RECONCILE_DELAY = 2
_CARD_RECONCILE_TERMINAL_WINDOW_HOURS = 48


@dataclass(frozen=True)
class _CardRepair:
    """A drifted card captured from the DB, ready to be repainted."""

    sub_id: int
    message_id: int
    text: str
    markup: InlineKeyboardMarkup | None
    target_hash: str
    original_hash: str | None
    # Set when the caption lives in its own message: the text to keep in sync,
    # the message holding it (None = not delivered / needs sending) and the
    # topic to send a lost description back into.
    description: str | None = None
    description_message_id: int | None = None
    description_topic_id: int | None = None
    # The card's media/description block as read at planning time; a resent
    # description is recorded only if the row still holds this block.
    original_media_ids: tuple[int, ...] = ()


async def _collect_card_repairs(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    max_repairs: int,
) -> tuple[list[_CardRepair], int]:
    """Render candidate cards and return those whose content drifted.

    Read-only and committed before any Telegram call: the API requests below
    must not run inside the transaction that later writes ``card_rendered_hash``.
    Returns the repairs plus how many candidates were examined.
    """
    cutoff = datetime.now(tz=ZoneInfo("UTC")) - timedelta(
        hours=_CARD_RECONCILE_TERMINAL_WINDOW_HOURS
    )
    repairs: list[_CardRepair] = []
    async with session_factory() as session:
        candidates = await list_cards_for_reconcile(
            session, stale_terminal_cutoff=cutoff
        )
        for sub in candidates:
            if len(repairs) >= max_repairs:
                break
            repair = await _card_repair_for(bot, session, sub)
            if repair is not None:
                repairs.append(repair)
        await session.commit()
        return repairs, len(candidates)


async def _card_repair_for(
    bot: Bot, session: AsyncSession, sub: Submission
) -> _CardRepair | None:
    """Return the repaint ``sub``'s card needs, or ``None`` when it is in sync."""
    if sub.topic_card_message_id is None:
        return None

    await _ensure_media_loaded(session, sub)
    want = _should_detach_description(sub)
    have = _description_detached(sub)
    # A caption that no longer fits but is still inside the card is a pending
    # layout switch: force the detached render so the repair splits it, even if
    # the stored hash happens to match an inline render.
    unfinished_split = want and not have
    detached = want or have

    text, kb = await _render_submission_card(bot, session, sub, detached=detached)
    is_terminal = sub.status in TERMINAL_STATUSES
    markup = None if is_terminal else kb
    description = sub.caption if detached else None
    target_hash = _card_render_hash(text, markup, description)
    if target_hash == sub.card_rendered_hash and not unfinished_split:
        return None

    description_message_id = None
    description_topic_id = None
    if description is not None:
        if have:
            ids = sub.topic_media_message_ids or []
            description_message_id = ids[0] if ids else None
        # Always resolved: the message may vanish between planning and applying,
        # and the resend path inside _apply_card_repair needs the topic.
        existing_topic = await get_user_topic(session, sub.user_id)
        description_topic_id = existing_topic.topic_id if existing_topic else None

    return _CardRepair(
        sub_id=sub.id,
        message_id=sub.topic_card_message_id,
        text=text,
        markup=markup,
        target_hash=target_hash,
        original_hash=sub.card_rendered_hash,
        description=description,
        description_message_id=description_message_id,
        description_topic_id=description_topic_id,
        original_media_ids=tuple(sub.topic_media_message_ids or ()),
    )


async def _apply_description_repair(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    repair: _CardRepair,
) -> bool:
    """Sync the detached description message before repainting the card.

    A missing description message is re-sent into the author's topic and its new
    ID recorded in a fresh transaction. The card's IDs are deliberately *not*
    cleared here: the card itself is alive, and dropping its IDs would orphan it
    in the topic while Recover posts a duplicate one.
    """
    if repair.description is None:
        return True

    if repair.description_message_id is not None:
        try:
            await bot.edit_message_text(
                text=repair.description,
                chat_id=config.moderator_group_id,
                message_id=repair.description_message_id,
            )
            return True
        except TelegramBadRequest as exc:
            err = str(exc).lower()
            if "message is not modified" in err:
                return True
            if not any(hint in err for hint in _CARD_GONE_HINTS):
                raise
        # The description message is gone — fall through and re-send it.

    if repair.description_topic_id is None:
        logger.warning(
            "Отдельное описание поста #%d потеряно, тема для повторной отправки не найдена",
            repair.sub_id,
        )
        return False

    try:
        sent = await bot.send_message(
            chat_id=config.moderator_group_id,
            message_thread_id=repair.description_topic_id,
            text=repair.description,
            disable_notification=True,
        )
    except Exception:
        logger.warning(
            "Не удалось повторно отправить отдельное описание поста #%d",
            repair.sub_id, exc_info=True,
        )
        return False

    try:
        async with session_factory() as session:
            saved = await save_topic_card_ids_if_unchanged(
                session, repair.sub_id, [sent.message_id], repair.message_id,
                list(repair.original_media_ids),
            )
            await session.commit()
    except Exception:
        logger.warning(
            "Не удалось сохранить ID нового описания поста #%d",
            repair.sub_id, exc_info=True,
        )
        await delete_delivered_card_messages(bot, [sent.message_id], repair.sub_id)
        return False
    if not saved:
        # The card was re-created meanwhile (media manager); its block is
        # authoritative, so the description sent here is surplus.
        logger.info(
            "Карточка поста #%d пересоздана во время починки, описание не записано",
            repair.sub_id,
        )
        await delete_delivered_card_messages(bot, [sent.message_id], repair.sub_id)
        return False
    return True


async def _apply_card_repair(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    repair: _CardRepair,
) -> bool:
    """Repaint one drifted card and record it. Returns True when recorded.

    The description is fixed before the card, and the hash is written only when
    both succeeded. ``TelegramRetryAfter`` and unexpected errors propagate.
    """
    if not await _apply_description_repair(bot, session_factory, repair):
        return False

    try:
        await _edit_card_with_retry(
            bot,
            repair.message_id,
            repair.text,
            repair.markup,
            sub_id=repair.sub_id,
        )
    except TelegramBadRequest as e:
        err = str(e).lower()
        if any(hint in err for hint in _CARD_GONE_HINTS):
            # The card is gone for good; Recover re-creates it on demand.
            async with session_factory() as session:
                await clear_topic_card_ids_if_unchanged(
                    session, repair.sub_id, repair.message_id
                )
                await session.commit()
            logger.info(
                "Карточка поста #%d потеряна в теме, ссылки очищены",
                repair.sub_id,
            )
            return False
        raise

    async with session_factory() as session:
        applied = await mark_card_rendered_if_unchanged(
            session, repair.sub_id, repair.target_hash, repair.original_hash
        )
        await session.commit()
    return applied


async def reconcile_submission_cards(
    bot: Bot,
    session_factory: async_sessionmaker[AsyncSession],
    *,
    max_repairs: int = _CARD_RECONCILE_MAX_REPAIRS,
) -> int:
    """Repaint topic cards whose Telegram content drifted from the DB.

    A card edit that failed (flood control, network outage) leaves the message
    frozen in a stale state — most visibly a processed post still showing as
    "НОВОЕ" with a live Edit button. Unlike topic titles, cards have no
    versioned outbox: the stored ``card_rendered_hash`` is the record of what
    Telegram confirmed, so any mismatch against a freshly computed render is
    drift.

    Drift detection, the API calls and the bookkeeping write are separate
    transactions, so neither the retry sleeps nor the inter-repair delay is ever
    held across a row lock on ``submissions``. Only mismatches hit the API, and
    at most *max_repairs* per pass, so a large backlog drains over several runs
    instead of burning the group's shared ``EditMessageText`` quota in one
    burst. Returns the number of cards fixed.
    """
    repairs, examined = await _collect_card_repairs(bot, session_factory, max_repairs)

    repaired = 0
    for repair in repairs:
        if repaired:
            await asyncio.sleep(_CARD_RECONCILE_DELAY)
        try:
            applied = await _apply_card_repair(bot, session_factory, repair)
        except TelegramRetryAfter as exc:
            # The rest of the pass would only hit the same ban; the next run
            # picks the remaining drift up.
            logger.warning(
                "Reconcile карточек: флуд-контроль на посте #%d (retry after %d с), "
                "проход остановлен",
                repair.sub_id, exc.retry_after,
            )
            break
        except Exception:
            logger.warning(
                "Reconcile карточек: не удалось починить пост #%d",
                repair.sub_id, exc_info=True,
            )
            continue
        if applied:
            repaired += 1

    if repaired:
        logger.info(
            "Reconcile карточек: починено %d из %d проверенных",
            repaired, examined,
        )
    return repaired


# A card edit that hit a flood wait longer than _CARD_EDIT_MAX_WAIT is repainted
# from a background task once the ban lifts, instead of waiting for the next
# reconcile pass (every 10 min). The task re-reads the DB, so it paints the
# card's latest state and does nothing if a later edit already got through.
_CARD_DEFER_MAX_ROUNDS = 3
_card_repaint_tasks: dict[int, asyncio.Task] = {}


def _defer_card_repaint(bot: Bot, sub_id: int, delay: float) -> None:
    """Schedule a background repaint of ``sub_id``'s card after ``delay`` s."""
    if sub_id in _card_repaint_tasks:
        logger.info("Карточка поста #%d уже ждёт повторной правки", sub_id)
        return
    logger.info(
        "Флуд-контроль при правке карточки поста #%d, повтор через %d с",
        sub_id, delay,
    )
    task = asyncio.create_task(_deferred_card_repaint(bot, sub_id, delay))
    _card_repaint_tasks[sub_id] = task
    task.add_done_callback(lambda _t: _card_repaint_tasks.pop(sub_id, None))


async def _deferred_card_repaint(bot: Bot, sub_id: int, delay: float) -> None:
    for _ in range(_CARD_DEFER_MAX_ROUNDS):
        await asyncio.sleep(delay)
        try:
            async with _session_factory() as session:
                sub = await get_submission(session, sub_id)
                repair = (
                    await _card_repair_for(bot, session, sub) if sub is not None else None
                )
                await session.commit()
            if repair is not None:
                await _apply_card_repair(bot, _session_factory, repair)
                logger.info("Карточка поста #%d обновлена после флуд-контроля", sub_id)
            return
        except TelegramRetryAfter as exc:
            delay = exc.retry_after
        except Exception:
            logger.warning(
                "Не удалось обновить карточку поста #%d после флуд-контроля",
                sub_id, exc_info=True,
            )
            return
    logger.warning(
        "Карточка поста #%d не обновлена: флуд-контроль после %d повторов, "
        "её поправит reconcile карточек",
        sub_id, _CARD_DEFER_MAX_ROUNDS,
    )


async def _mark_card_outdated(bot: Bot, msg_id: int, sub_id: int) -> None:
    """Flag a stale topic card (>48h, couldn't be deleted) as outdated.

    Rewrites the card text and removes its keyboard. Best-effort: editing our
    own messages has no age limit, but the card may already be gone — log and
    move on either way.
    """
    try:
        await bot.edit_message_text(
            text=TOPIC_CARD_OUTDATED.format(sub_id=sub_id),
            chat_id=config.moderator_group_id,
            message_id=msg_id,
            reply_markup=None,
        )
    except Exception:
        logger.debug(
            "Не удалось пометить устаревшую карточку %d (пост #%d)",
            msg_id, sub_id, exc_info=True,
        )


async def delete_submission_card(
    bot: Bot,
    session: AsyncSession,
    submission: Submission,
) -> bool:
    """Delete all topic messages for a submission (media + card). Best-effort.

    Clears ``topic_*`` ID columns from the submission row on full success only.
    """
    ids_to_delete: list[int] = list(submission.topic_media_message_ids or [])
    if submission.topic_card_message_id is not None:
        ids_to_delete.append(submission.topic_card_message_id)

    if not ids_to_delete:
        return True

    success = True
    for msg_id in ids_to_delete:
        try:
            await bot.delete_message(config.moderator_group_id, msg_id)
        except TelegramBadRequest as e:
            err = str(e).lower()
            if "message to delete not found" in err:
                pass  # Already gone — treat as success
            elif "message can't be deleted" in err:
                # Telegram forbids deleting messages older than 48h. The orphaned
                # block stays in the topic, but editing our own messages has no
                # age limit — so flag the stale card as outdated and strip its
                # button so moderators don't act on the leftover copy. Not a
                # failure: the fresh block is posted right after by the caller.
                if msg_id == submission.topic_card_message_id:
                    await _mark_card_outdated(bot, msg_id, submission.id)
                logger.info(
                    "Сообщение %d старше 48ч и не может быть удалено (пост #%d) — "
                    "остаётся в теме как осиротевшее",
                    msg_id, submission.id,
                )
            elif _is_topic_closed(e):
                logger.error(
                    "Тема форума закрыта при удалении сообщения %d (пост #%d), пытаемся открыть",
                    msg_id, submission.id,
                )
                existing_topic = await get_user_topic(session, submission.user_id)
                if existing_topic and await _try_reopen_topic(bot, existing_topic.topic_id):
                    try:
                        await bot.delete_message(config.moderator_group_id, msg_id)
                    except Exception:
                        logger.warning(
                            "Не удалось удалить сообщение %d после открытия темы (пост #%d)",
                            msg_id, submission.id,
                        )
                        success = False
                else:
                    success = False
            else:
                logger.warning(
                    "Не удалось удалить сообщение %d из темы (пост #%d)",
                    msg_id, submission.id,
                    exc_info=True,
                )
                success = False
        except Exception:
            logger.warning(
                "Не удалось удалить сообщение %d из темы (пост #%d)",
                msg_id, submission.id,
                exc_info=True,
            )
            success = False

    if success:
        await clear_topic_card_ids(session, submission.id)
    return success


# ── Legacy legend pin cleanup ──────────────────────────────────────

async def cleanup_legacy_legend_pin(bot: Bot, session: AsyncSession) -> None:
    """Remove the standalone legend pin — the legend now lives inside the dashboard.

    One-shot migration run at startup: unpins and deletes the ``general:legend``
    message, then drops its ``system_messages`` row so this becomes a no-op on
    every later start. Telegram refuses to delete messages past its age limit
    ("message can't be deleted") — an old legend is edited into a pointer to the
    dashboard instead. Either way the row is dropped: keeping it would only make
    every later startup retry an operation that cannot succeed. Idempotent and
    safe when no such message ever existed.
    """
    async with _general_topic_nav_lock:
        legend = await get_system_message(session, "general:legend")
        if legend is None:
            return

        try:
            await bot.unpin_chat_message(
                chat_id=legend.chat_id, message_id=legend.message_id
            )
        except TelegramAPIError as e:
            logger.debug("Не удалось открепить старую легенду: %s", e)

        try:
            await bot.delete_message(
                chat_id=legend.chat_id, message_id=legend.message_id
            )
        except TelegramAPIError as e:
            err = str(e).lower()
            if "message to delete not found" not in err and "message_id_invalid" not in err:
                # Too old to delete — leave a pointer so the stale legend in the
                # history doesn't contradict the one inside the dashboard.
                try:
                    await bot.edit_message_text(
                        chat_id=legend.chat_id,
                        message_id=legend.message_id,
                        text=LEGEND_MOVED_NOTICE,
                        disable_web_page_preview=True,
                    )
                    logger.info(
                        "Старую легенду (message_id=%d) удалить нельзя — заменена на указатель",
                        legend.message_id,
                    )
                except TelegramAPIError as edit_error:
                    logger.warning(
                        "Старую легенду (message_id=%d) не удалось ни удалить (%s), "
                        "ни отредактировать (%s) — уберите её вручную",
                        legend.message_id, e, edit_error,
                    )

        await delete_system_message(session, "general:legend")
        logger.info(
            "Запись о старой легенде удалена (message_id=%d) — легенда переехала в сводку",
            legend.message_id,
        )
