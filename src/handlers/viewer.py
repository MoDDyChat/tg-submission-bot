"""Viewer submission handlers: receiving posts and cancellation."""

import asyncio
import html
import time

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession

import core.messages as msg
from core.logging import fmt_user, get_logger
from db.models import User
from db.queries import (
    get_submission_with_user,
    transition_submission_status,
)
from filters.is_moderator import IsModerator
from keyboards.callbacks import ViewerCancelCB
from services import topic_notifications, topics
from services.author_card import request_author_card
from services.dashboard import request_dashboard
from services.submission_intake import (
    buffer_media_group_message,
    intake_albums,
    submit_single_media,
    submit_text,
)
from services.topics_queue import request_queue_render

logger = get_logger(__name__)

router = Router()


async def _banned_reply(message: Message, db_user: User) -> None:
    """Tell a banned viewer that their submission is not accepted."""
    await message.answer(
        msg.YOU_ARE_BANNED.format(
            reason=html.escape(db_user.ban_reason or "Не указана")
        ),
        parse_mode="HTML",
    )


async def _drop_banned_group(group_id: str) -> None:
    """Forget a banned viewer's album once it stops arriving."""
    await asyncio.sleep(intake_albums.wait + 1)
    intake_albums.messages.pop(group_id, None)
    intake_albums.timestamps.pop(group_id, None)


@router.message(F.media_group_id, F.photo | F.video | F.animation | F.document, ~IsModerator())
async def handle_media_group(
    message: Message,
    session: AsyncSession,
    db_user: User,
) -> None:
    """Collect media group messages into a buffer."""
    if db_user.is_banned:
        group_id = message.media_group_id
        if group_id not in intake_albums.messages:
            intake_albums.messages[group_id] = []
            intake_albums.timestamps[group_id] = time.monotonic()
            await _banned_reply(message, db_user)
            asyncio.create_task(_drop_banned_group(group_id))
        return

    await buffer_media_group_message(message, db_user)


@router.message(F.photo | F.video | F.animation | F.document, ~IsModerator())
async def handle_single_media(
    message: Message,
    session: AsyncSession,
    db_user: User,
) -> None:
    """Handle a single media message (not part of a media group)."""
    if db_user.is_banned:
        await _banned_reply(message, db_user)
        return

    await submit_single_media(message, session, db_user)


@router.message(F.text & ~F.text.startswith("/"), ~IsModerator())
async def handle_text_submission(
    message: Message,
    session: AsyncSession,
    db_user: User,
) -> None:
    """Handle text-only submission (no media attachment)."""
    if db_user.is_banned:
        await _banned_reply(message, db_user)
        return

    await submit_text(message, session, db_user)


@router.callback_query(ViewerCancelCB.filter())
async def handle_viewer_cancel(
    callback: CallbackQuery,
    callback_data: ViewerCancelCB,
    session: AsyncSession,
    db_user: User,
) -> None:
    """Viewer cancels their pending submission."""
    sub = await get_submission_with_user(session, callback_data.sub_id)

    if sub is None:
        await callback.answer(msg.SUBMISSION_NOT_FOUND, show_alert=True)
        return

    if sub.user_id != db_user.id:
        await callback.answer(msg.NOT_YOUR_SUBMISSION, show_alert=True)
        return

    if sub.status != "pending":
        await callback.answer(
            msg.SUBMISSION_CANT_CANCEL.format(status=sub.status), show_alert=True
        )
        return

    won = await transition_submission_status(
        session, sub.id, "cancelled", expected={"pending"}
    )
    if not won:
        # Lost the atomic check-and-set race: someone else already finalised
        # the post — skip every side effect.
        await callback.answer(
            msg.SUBMISSION_CANT_CANCEL.format(status="cancelled"), show_alert=True
        )
        return

    sub.status = "cancelled"
    # Claim → call → record: make the transition durable before any Telegram I/O.
    await session.commit()
    await topic_notifications.notify_viewer_cancelled(callback.bot, session, sub)
    await topics.finalize_submission_card(callback.bot, session, sub)
    await topics.request_topic_title_sync(session, sub.user.id)
    request_queue_render()
    request_dashboard()
    request_author_card(db_user.id)

    logger.info("%s отменил пост #%d", fmt_user(db_user), sub.id)

    try:
        await callback.message.edit_text(msg.SUBMISSION_CANCELLED.format(sub_id=sub.id))
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise
    await callback.answer(msg.SUBMISSION_CANCELLED.format(sub_id=sub.id))

