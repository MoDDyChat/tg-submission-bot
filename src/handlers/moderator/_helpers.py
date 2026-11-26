"""Shared helpers: constants, tracked-message cleanup, submission lock checks."""

import core.messages as msg
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from core.logging import get_logger
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import TERMINAL_STATUSES  # noqa: F401 — реэкспорт для handler-модулей
from states.moderator import ModeratorReview

logger = get_logger(__name__)

# State data keys that hold message IDs requiring cleanup
_TRACKED_MESSAGE_KEYS = (
    "media_message_ids",     # list[int] — album/media preview
    "actions_message_id",    # int — action buttons message
    "prompt_message_id",     # int — edit/reject prompt
    "caption_copy_message_id",   # int | None — caption copy during editing
    "schedule_message_id",   # int — calendar/time picker
    "wizard_message_id",     # int — tag wizard message
    "management_message_id", # int — moderator home / management menu message
    "media_manager_message_id",  # int | None — media manager screen
    "media_added_message_ids",   # list[int] — newly added media messages
)


async def _delete_tracked_messages(
    bot,
    chat_id: int,
    data: dict,
    *,
    skip_keys: frozenset[str] = frozenset(),
) -> None:
    """Best-effort deletion of all tracked messages from FSM state data."""
    for key in _TRACKED_MESSAGE_KEYS:
        if key in skip_keys:
            continue
        value = data.get(key)
        if value is None:
            continue
        ids = value if isinstance(value, list) else [value]
        for msg_id in ids:
            try:
                await bot.delete_message(chat_id, msg_id)
            except Exception:
                pass


async def _return_to_viewing_post(
    state: FSMContext,
    sub_id: int | None,
    data: dict,
) -> None:
    """Return to the post preview after a dialog closed, keeping tracked messages.

    ``media_message_ids`` / ``actions_message_id`` stay so a later «Закрыть» still
    cleans them up; the dialog's own ``schedule_message_id`` / ``prompt_message_id``
    are cleared because those messages were answered or deleted by the dialog.
    """
    await state.set_state(ModeratorReview.viewing_post)
    await state.update_data(
        sub_id=sub_id,
        media_message_ids=data.get("media_message_ids", []),
        actions_message_id=data.get("actions_message_id"),
        schedule_message_id=None,
        prompt_message_id=None,
    )


async def _drop_pending_publication(session: AsyncSession, sub_id: int) -> int | None:
    """Delete the publication row of *sub_id*; return its id, or None if there was none.

    Used when a submission leaves the ``scheduled`` status through a terminal
    transition (reject) instead of the regular unschedule flow — otherwise the
    publication row survives with ``published_at IS NULL`` and keeps showing up
    in the schedule post, gets its job recreated on every restart and is
    eventually marked dead.

    Only the DB side happens here.  Cancelling the APScheduler job cannot be
    rolled back, so the caller must do it via ``cancel_scheduled`` *after* the
    commit succeeds: a crash in that window merely leaves a job that fires into
    a missing publication (logged and skipped), whereas cancelling first would
    leave a still-``scheduled`` post with no job at all.
    """
    from db.queries import delete_publication, get_publication_by_submission

    pub = await get_publication_by_submission(session, sub_id)
    if pub is None:
        return None

    pub_id = pub.id
    await delete_publication(session, pub_id)
    return pub_id


async def _extend_submission_lock_from_state(
    session: AsyncSession,
    state: FSMContext,
    moderator_id: int,
) -> bool:
    """Extend the submission lock using sub_id from FSM state.

    Returns True if the lock is still owned by *moderator_id*, False if lost/expired.
    Gets ``sub_id`` from FSM state data.
    """
    from core.config import config
    from services import edit_lock

    data = await state.get_data()
    sub_id = data.get("sub_id")
    if not sub_id:
        return False
    return await edit_lock.extend_lock(
        session, "submission", str(sub_id), moderator_id,
        ttl_seconds=config.edit_lock_ttl_seconds,
    )


async def _ensure_submission_lock(
    event,
    session: AsyncSession,
    state: FSMContext,
    moderator_id: int,
    *,
    sub_id: int | None = None,
    alert: bool,
    delete_tracked: bool = False,
    delete_event_message: bool = False,
) -> bool:
    """Extend the submission lock, or answer the event with the lock-lost notice.

    Extends the lock of *sub_id* (or of the ``sub_id`` stored in FSM state when it
    is None) and returns True while *moderator_id* still owns it.

    On a lost lock the sequence is: optionally delete the tracked messages, clear
    the FSM state, optionally delete the event's own message, then answer the
    event — as an alert (``alert=True``, callbacks) or as a plain reply
    (``alert=False``, messages).  The choice is a flag rather than an
    ``isinstance`` check so both aiogram event types and test doubles behave the
    same way.

    Tracked messages are cleaned up in ``event.bot``/``event.chat`` for a Message;
    a CallbackQuery has no ``chat``, so its ``event.message.chat`` is used.
    """
    from core.config import config
    from services import edit_lock

    if sub_id is not None:
        locked = await edit_lock.extend_lock(
            session, "submission", str(sub_id), moderator_id,
            ttl_seconds=config.edit_lock_ttl_seconds,
        )
    else:
        locked = await _extend_submission_lock_from_state(session, state, moderator_id)
    if locked:
        return True

    if delete_tracked:
        data = await state.get_data()
        chat = getattr(event, "chat", None) or event.message.chat
        await _delete_tracked_messages(event.bot, chat.id, data)
    await state.clear()
    if delete_event_message:
        try:
            await event.delete()
        except Exception:
            pass
    if alert:
        await event.answer(msg.MODERATOR_LOCK_LOST, show_alert=True)
    else:
        await event.answer(msg.MODERATOR_LOCK_LOST)
    return False


async def edit_or_send_tracked(
    bot,
    chat_id: int,
    state: FSMContext,
    text: str,
    reply_markup,
    *,
    state_key: str,
    message_id: int | None = None,
    warning: str,
) -> int:
    """Edit the tracked message, or send a new one when it cannot be edited.

    ``target`` is *message_id* or the id stored in FSM state under *state_key*.
    A missing/unknown target and Telegram's "message to edit not found" both fall
    back to sending a fresh message; "message is not modified" keeps the existing
    one.  The id actually on screen is written back to *state_key* so the next
    render (and the tracked-message cleanup) uses it.

    *warning* is a ``%s`` log template used for every other ``TelegramBadRequest``.
    """
    data = await state.get_data()
    target_message_id = message_id or data.get(state_key)

    if target_message_id is not None:
        try:
            await bot.edit_message_text(
                text,
                chat_id=chat_id,
                message_id=target_message_id,
                parse_mode="HTML",
                reply_markup=reply_markup,
            )
            await state.update_data(**{state_key: target_message_id})
            return target_message_id
        except TelegramBadRequest as exc:
            error_text = str(exc).lower()
            if "message is not modified" in error_text:
                await state.update_data(**{state_key: target_message_id})
                return target_message_id
            if "message to edit not found" not in error_text:
                logger.warning(warning, exc)

    sent = await bot.send_message(
        chat_id,
        text,
        parse_mode="HTML",
        reply_markup=reply_markup,
    )
    await state.update_data(**{state_key: sent.message_id})
    return sent.message_id
