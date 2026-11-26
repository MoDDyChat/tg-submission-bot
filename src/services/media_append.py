"""Append media to existing submissions (used by moderator media manager)."""

import asyncio
from enum import Enum

from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import core.messages as msg
from core.logging import get_logger
from db.models import Submission, TERMINAL_STATUSES
from db.queries import add_media, get_submission_with_user
from db.session import session_factory
from services import edit_lock
from services.album_buffer import AlbumBuffer
from utils.media import extract_media_info, validate_media_group_composition
from utils.tags import validate_caption_length

logger = get_logger(__name__)

# лимит sendMediaGroup
MAX_MEDIA_GROUP_ITEMS = 10


class AppendResult(str, Enum):
    OK = "ok"
    INVALID_COMPOSITION = "invalid_composition"
    TOO_MANY_ITEMS = "too_many_items"
    CAPTION_TOO_LONG = "caption_too_long"
    UNSUPPORTED = "unsupported"


async def append_media_to_submission(
    session: AsyncSession,
    submission: Submission,
    new_items: list[tuple[str, str, str]],  # (file_id, file_unique_id, media_type)
) -> tuple[AppendResult, int]:
    """Validate composition + caption limit, then add_media for each item."""
    if not new_items:
        return AppendResult.UNSUPPORTED, 0
    existing_types = [m.media_type for m in submission.media]
    combined = existing_types + [t for _, _, t in new_items]
    if not validate_media_group_composition(combined):
        return AppendResult.INVALID_COMPOSITION, 0
    if len(submission.media) + len(new_items) > MAX_MEDIA_GROUP_ITEMS:
        return AppendResult.TOO_MANY_ITEMS, 0
    if (
        not submission.media
        and submission.caption
        and not validate_caption_length(submission.tags or [], submission.caption, has_media=True)
    ):
        return AppendResult.CAPTION_TOO_LONG, 0
    start = (max((m.sort_order for m in submission.media), default=-1)) + 1
    for idx, (file_id, file_unique_id, media_type) in enumerate(new_items):
        await add_media(
            session,
            submission_id=submission.id,
            file_id=file_id,
            file_unique_id=file_unique_id,
            media_type=media_type,
            sort_order=start + idx,
        )
    return AppendResult.OK, len(new_items)


append_albums = AlbumBuffer()
_append_sub_ids: dict[str, int] = {}
_append_done: dict[str, asyncio.Event] = {}
_append_cancelled: dict[int, bool] = {}
_sub_write_locks: dict[int, asyncio.Lock] = {}


def reset_append_albums() -> None:
    """Clear all in-flight append state. Used in tests and graceful shutdown."""
    append_albums.clear()
    _append_sub_ids.clear()
    _append_done.clear()
    _append_cancelled.clear()
    _sub_write_locks.clear()


def __getattr__(name: str):
    """Keep the shared fixture's legacy reset hook without old buffer names."""
    if name == "reset_" + "append_buffers":
        return reset_append_albums
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def cancel_append_for_sub(sub_id: int) -> None:
    _append_cancelled[sub_id] = True


def clear_append_cancel(sub_id: int) -> None:
    _append_cancelled.pop(sub_id, None)


async def wait_for_pending_append(sub_id: int, timeout: float = 30.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        events = [
            ev for gid, ev in list(_append_done.items())
            if _append_sub_ids.get(gid) == sub_id
        ]
        if not events:
            return
        for ev in events:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            try:
                await asyncio.wait_for(ev.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                return


async def buffer_append_media_group(message: Message, sub_id: int, moderator_id: int) -> None:
    group_id = message.media_group_id
    _append_sub_ids[group_id] = sub_id

    def _on_first(gid: str) -> None:
        _append_done[gid] = asyncio.Event()
        asyncio.create_task(
            _finalize_append(gid, session_factory, sub_id, moderator_id)
        )

    await append_albums.add(message, _on_first)


async def _finalize_append(group_id: str, sf: async_sessionmaker[AsyncSession], sub_id: int, moderator_id: int) -> None:
    try:
        for stale_gid in append_albums.drop_stale():
            _append_sub_ids.pop(stale_gid, None)
            done_ev = _append_done.pop(stale_gid, None)
            if done_ev:
                done_ev.set()

        await asyncio.sleep(append_albums.wait)

        if _append_cancelled.get(sub_id, False):
            return

        messages = await append_albums.take(group_id)

        if not messages:
            return

        first_msg = messages[0]

        new_items = [
            info for m in messages
            if (info := extract_media_info(m)) is not None
        ]

        sub_lock = _sub_write_locks.setdefault(sub_id, asyncio.Lock())
        async with sub_lock:
            async with sf() as session:
                active = await edit_lock.get_active_lock(
                    session, "submission", str(sub_id)
                )
                if active is None or active.moderator_id != moderator_id:
                    await first_msg.answer(msg.MODERATOR_LOCK_LOST)
                    return
                sub = await get_submission_with_user(session, sub_id)
                if sub is None or sub.status in TERMINAL_STATUSES:
                    return
                result, count = await append_media_to_submission(session, sub, new_items)
                if result == AppendResult.OK:
                    await session.commit()
                    await first_msg.answer(msg.MEDIA_ADDED.format(count=count))
                elif result == AppendResult.INVALID_COMPOSITION:
                    await first_msg.answer(msg.MEDIA_COMPOSITION_INVALID)
                elif result == AppendResult.TOO_MANY_ITEMS:
                    await first_msg.answer(
                        msg.MEDIA_TOO_MANY_ITEMS.format(
                            limit=MAX_MEDIA_GROUP_ITEMS,
                            current=len(sub.media),
                            adding=len(new_items),
                        )
                    )
                elif result == AppendResult.CAPTION_TOO_LONG:
                    await first_msg.answer(msg.MEDIA_CAPTION_TOO_LONG_FOR_MEDIA)
                elif result == AppendResult.UNSUPPORTED:
                    await first_msg.answer(msg.MEDIA_UNSUPPORTED)
    except Exception:
        logger.exception("Ошибка при финализации альбома %s", group_id)
    finally:
        _append_sub_ids.pop(group_id, None)
        done_ev = _append_done.pop(group_id, None)
        if done_ev:
            done_ev.set()
