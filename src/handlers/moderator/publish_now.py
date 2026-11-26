"""Moderator: publish now (immediate publication) handlers."""

import html
from datetime import datetime, timezone

from zoneinfo import ZoneInfo

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery
from sqlalchemy.ext.asyncio import AsyncSession

import core.messages as msg
from core.config import config
from core.exceptions import PublishFailedError, PublishStateUnknownError
from core.logging import get_logger
from db.models import User
from db.queries import (
    create_publication,
    delete_publication,
    get_publication,
    get_submission_with_user,
    mark_publication_dead,
    transition_submission_status,
)
from keyboards.callbacks import ConfirmCB, SubmissionCB
from keyboards.moderator import confirm_publish_now_kb
from services import edit_lock
from services.author_card import request_author_card
from services.dashboard import request_dashboard
from services.publisher import publish_post
from services.topics_queue import request_queue_render
from states.moderator import ModeratorReview
from db.session import session_factory
from utils.formatting import build_publication_confirm

from ._helpers import _delete_tracked_messages, _return_to_viewing_post

logger = get_logger(__name__)

router = Router()
PUBLISHABLE_STATUSES = {"pending"}


async def _revert_unpublished(pub_id: int, sub_id: int) -> None:
    """Undo a failed immediate publication in its own short transaction.

    ``publish_post`` may have committed nothing at all or may have partially
    written; the recovery session re-reads the row so a publication that did
    land (``published_at`` set elsewhere) is never reverted or deleted.
    """
    async with session_factory() as recovery_session:
        fresh_pub = await get_publication(recovery_session, pub_id)
        if fresh_pub and fresh_pub.published_at is None:
            reverted = await transition_submission_status(
                recovery_session, sub_id, "pending", expected={"scheduled"},
            )
            if reverted:
                await delete_publication(recovery_session, fresh_pub.id)
                await recovery_session.commit()


@router.callback_query(SubmissionCB.filter(F.action == "publish_now"))
async def handle_publish_now_start(
    callback: CallbackQuery,
    callback_data: SubmissionCB,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    sub = await get_submission_with_user(session, callback_data.sub_id)
    if sub is None or sub.status not in PUBLISHABLE_STATUSES:
        await callback.answer(msg.SUBMISSION_NOT_AVAILABLE, show_alert=True)
        return

    # Extend lock to keep session alive
    still_mine = await edit_lock.extend_lock(
        session, "submission", str(callback_data.sub_id), db_user.id,
        ttl_seconds=config.edit_lock_ttl_seconds,
    )
    if not still_mine:
        await state.clear()
        await callback.answer(msg.MODERATOR_LOCK_LOST, show_alert=True)
        return

    data = await state.get_data()
    await state.set_state(ModeratorReview.confirm_publish_now)
    await state.update_data(sub_id=callback_data.sub_id)

    tz = ZoneInfo(config.timezone)
    now_local = datetime.now(tz)
    # Длинное описание не влезает в экран подтверждения вместе с заголовком —
    # тогда оно уходит отдельным сообщением первым, а заголовок с кнопками ниже.
    header, detached_caption = build_publication_confirm(
        msg.CONFIRM_PUBLISH_NOW,
        sub_id=sub.id,
        caption=sub.caption,
        publish_at=now_local,
        tags=sub.tags,
    )
    if detached_caption is not None:
        sent = await callback.message.answer(detached_caption, parse_mode="HTML")
        await state.update_data(
            media_message_ids=data.get("media_message_ids", []) + [sent.message_id],
        )
    schedule_msg = await callback.message.answer(
        header,
        reply_markup=confirm_publish_now_kb(),
        parse_mode="HTML",
    )
    await state.update_data(schedule_message_id=schedule_msg.message_id)
    await callback.answer()


@router.callback_query(ModeratorReview.confirm_publish_now, ConfirmCB.filter(F.action == "yes"))
async def handle_publish_now_confirm(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    data = await state.get_data()
    sub_id = data["sub_id"]

    sub = await get_submission_with_user(session, sub_id)
    if not sub or sub.status not in PUBLISHABLE_STATUSES:
        await callback.answer(msg.SUBMISSION_NOT_AVAILABLE, show_alert=True)
        await _delete_tracked_messages(callback.bot, callback.message.chat.id, data)
        await state.clear()
        return

    # Extend lock before publishing
    still_mine = await edit_lock.extend_lock(
        session, "submission", str(sub_id), db_user.id,
        ttl_seconds=config.edit_lock_ttl_seconds,
    )
    if not still_mine:
        await state.clear()
        await callback.answer(msg.MODERATOR_LOCK_LOST, show_alert=True)
        return

    # Claim the post atomically before creating the publication: of two
    # concurrent confirmations exactly one wins, the loser must not create
    # a second Publication or publish twice.
    won = await transition_submission_status(
        session, sub_id, "scheduled", expected=PUBLISHABLE_STATUSES,
    )
    if not won:
        await callback.answer(msg.SUBMISSION_NOT_AVAILABLE, show_alert=True)
        await _delete_tracked_messages(callback.bot, callback.message.chat.id, data)
        await state.clear()
        return

    now_utc = datetime.now(timezone.utc)
    pub = await create_publication(session, sub_id, now_utc)
    await session.commit()

    try:
        await callback.message.delete()
    except Exception:
        pass

    try:
        await publish_post(
            callback.bot, session_factory,
            pub.id, sub.id,
            actor=db_user,
        )
        logger.info("Пост #%d опубликован немедленно", sub_id)

        # Release lock after successful publish
        await edit_lock.release_lock(session, "submission", str(sub_id), db_user.id)

        request_queue_render()
        request_dashboard()
        request_author_card(sub.user.id)

        await _delete_tracked_messages(
            callback.bot, callback.message.chat.id, data,
            skip_keys=frozenset({"schedule_message_id"}),
        )

        await state.clear()
        await callback.message.answer(
            msg.PUBLISHED_NOW_OK.format(sub_id=sub_id),
        )
    except PublishFailedError as exc:
        logger.warning("Не удалось опубликовать пост #%d немедленно: %s", sub_id, exc)
        await _revert_unpublished(pub.id, sub_id)
        await _return_to_viewing_post(state, sub_id, data)
        await callback.message.answer(
            msg.PUBLISH_NOW_FAILED.format(sub_id=sub_id, error=html.escape(str(exc))),
        )
    except PublishStateUnknownError:
        # The channel may already have the post, so reverting and deleting the
        # publication would allow a retry and post it twice. Marking it dead
        # keeps restart recovery away from it (recover skips dead rows).
        logger.exception(
            "Не удалось надёжно синхронизировать публикацию поста #%d после отправки", sub_id
        )
        try:
            async with session_factory() as recovery_session:
                await mark_publication_dead(recovery_session, pub.id)
                await recovery_session.commit()
        except Exception:
            logger.exception(
                "Не удалось пометить публикацию поста #%d мёртвой после неизвестного состояния",
                sub_id,
            )
        await _return_to_viewing_post(state, sub_id, data)
        await callback.message.answer(msg.PUBLISH_NOW_STATE_UNKNOWN.format(sub_id=sub_id))
    except Exception as exc:
        logger.exception("Не удалось опубликовать пост #%d немедленно", sub_id)
        await _revert_unpublished(pub.id, sub_id)
        await _return_to_viewing_post(state, sub_id, data)
        await callback.message.answer(
            msg.PUBLISH_NOW_FAILED.format(sub_id=sub_id, error=html.escape(str(exc))),
        )
    await callback.answer()


@router.callback_query(ModeratorReview.confirm_publish_now, ConfirmCB.filter(F.action == "no"))
async def handle_publish_now_cancel(
    callback: CallbackQuery,
    session: AsyncSession,
    state: FSMContext,
    db_user: User,
) -> None:
    try:
        await callback.message.delete()
    except Exception:
        pass

    data = await state.get_data()
    sub_id = data.get("sub_id")
    if sub_id:
        await edit_lock.extend_lock(
            session, "submission", str(sub_id), db_user.id,
            ttl_seconds=config.edit_lock_ttl_seconds,
        )
    await _return_to_viewing_post(state, sub_id, data)
    await callback.answer("Отменено.")
