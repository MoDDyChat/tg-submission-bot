"""Shared render cycle for bot-managed pinned messages.

Dashboard, queue board, schedule board and author card all keep one message per
key in ``system_messages`` and update it in place. This module owns the common
cycle: try to edit the recorded message, fall back to creating a new one when
Telegram says it is gone, and record the resulting ``message_id``.

The caller owns the checksum skip and commits the read-only transaction before
calling: no DB work here happens before the first Telegram call.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger
from db.models import SystemMessage
from db.queries import delete_system_message, upsert_system_message

if TYPE_CHECKING:
    from aiogram.types import InlineKeyboardMarkup

logger = get_logger(__name__)


def is_unchanged(existing: SystemMessage | None, cs: str) -> bool:
    """Whether the recorded row already holds this exact payload checksum."""
    return (
        existing is not None
        and bool(existing.payload)
        and existing.payload.get("checksum") == cs
    )


async def send_and_pin(
    bot: Bot,
    chat_id: int,
    text: str,
    *,
    what: str,
    thread_id: int | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> int:
    """Send *text* and pin it; a failed pin is logged, never raised.

    The ``message_id`` matters more than the pin: if the caller cannot record
    it, the next render sends another copy of the same board.
    """
    sent = await bot.send_message(
        chat_id,
        text,
        parse_mode="HTML",
        disable_notification=True,
        disable_web_page_preview=True,
        **({"message_thread_id": thread_id} if thread_id is not None else {}),
        **({"reply_markup": reply_markup} if reply_markup is not None else {}),
    )
    try:
        await bot.pin_chat_message(chat_id, sent.message_id, disable_notification=True)
    except TelegramAPIError as e:
        logger.warning("Не удалось закрепить %s: %s", what, e)
    return sent.message_id


async def render_pinned_message(
    bot: Bot,
    session: AsyncSession,
    *,
    key: str,
    existing: SystemMessage | None,
    text: str,
    payload: dict,
    chat_id: int,
    what: str,
    reply_markup: InlineKeyboardMarkup | None = None,
    thread_id: int | None = None,
    recreate_missing: bool = True,
    raise_retry_after: bool = False,
) -> int | None:
    """Edit the recorded message in place, or recreate it when it is gone.

    ``what`` is the genitive name of the board used in log lines ("дашборда").
    Returns the recorded ``message_id``, or ``None`` when nothing was rendered.
    """
    if existing is not None:
        try:
            await bot.edit_message_text(
                chat_id=existing.chat_id,
                message_id=existing.message_id,
                text=text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                **({"reply_markup": reply_markup} if reply_markup is not None else {}),
            )
            await upsert_system_message(
                session,
                key,
                existing.chat_id,
                existing.message_id,
                payload=payload,
            )
            await session.commit()
            return existing.message_id
        except TelegramRetryAfter as e:
            if raise_retry_after:
                raise
            logger.warning("Ошибка при обновлении %s: %s", what, e)
            return None
        except TelegramAPIError as e:
            err = str(e).lower()
            if "message is not modified" in err:
                await upsert_system_message(
                    session,
                    key,
                    existing.chat_id,
                    existing.message_id,
                    payload=payload,
                )
                await session.commit()
                return existing.message_id
            if (
                "message to edit not found" not in err
                and "message_id_invalid" not in err
            ):
                logger.warning("Ошибка при обновлении %s: %s", what, e)
                return None
            if not recreate_missing:
                await delete_system_message(session, key)
                await session.commit()
                logger.warning(
                    "%s потеряно (message_id=%d), запись удалена",
                    what,
                    existing.message_id,
                )
                return None
            logger.info(
                "Сообщение %s не найдено (message_id=%d), пересоздаём",
                what,
                existing.message_id,
            )
        # Fall through to create a new message

    elif not recreate_missing:
        return None

    mid = await send_and_pin(
        bot,
        chat_id,
        text,
        what=what,
        thread_id=thread_id,
        reply_markup=reply_markup,
    )
    await upsert_system_message(session, key, chat_id, mid, payload=payload)
    await session.commit()
    logger.info("Создано сообщение %s (message_id=%d)", what, mid)
    return mid
