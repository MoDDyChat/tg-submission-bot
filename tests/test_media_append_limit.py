"""Limit of MAX_MEDIA_GROUP_ITEMS attachments when appending media."""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import core.messages as messages
from handlers.moderator import media
from services import edit_lock
from services.media_append import AppendResult
from tests.helpers import (
    FakeSessionFactory,
    FakeState,
    make_media,
    make_message,
    make_photo_sizes,
    make_submission,
    make_user,
)


def _photos(count: int, submission_id: int = 1) -> list:
    return [
        make_media(
            media_id=idx + 1,
            submission_id=submission_id,
            file_id=f"fid{idx}",
            file_unique_id=f"fuid{idx}",
            sort_order=idx,
        )
        for idx in range(count)
    ]


# ── append_media_to_submission: граница лимита ──────────────────────


async def test_append_eleventh_item_rejected() -> None:
    """10 фото + 1 фото → TOO_MANY_ITEMS, add_media не вызван."""
    import services.media_append as m

    submission = make_submission(sub_id=1, media=_photos(10))
    session = AsyncMock()

    with patch.object(m, "add_media", AsyncMock()) as mock_add:
        result, count = await m.append_media_to_submission(
            session, submission, [("fid10", "fuid10", "photo")]
        )

    assert result == m.AppendResult.TOO_MANY_ITEMS
    assert count == 0
    mock_add.assert_not_called()


async def test_append_tenth_item_allowed() -> None:
    """9 фото + 1 фото → OK, 10 — ещё можно."""
    import services.media_append as m

    submission = make_submission(sub_id=1, media=_photos(9))
    session = AsyncMock()

    with patch.object(m, "add_media", AsyncMock()) as mock_add:
        result, count = await m.append_media_to_submission(
            session, submission, [("fid9", "fuid9", "photo")]
        )

    assert result == m.AppendResult.OK
    assert count == 1
    mock_add.assert_awaited_once_with(
        session, submission_id=1, file_id="fid9",
        file_unique_id="fuid9", media_type="photo", sort_order=9,
    )


async def test_append_album_of_two_to_nine_photo_post_rejected() -> None:
    """9 фото + альбом из 2 → TOO_MANY_ITEMS, add_media не вызван."""
    import services.media_append as m

    submission = make_submission(sub_id=1, media=_photos(9))
    session = AsyncMock()

    with patch.object(m, "add_media", AsyncMock()) as mock_add:
        result, count = await m.append_media_to_submission(
            session,
            submission,
            [("fid9", "fuid9", "photo"), ("fid10", "fuid10", "photo")],
        )

    assert result == m.AppendResult.TOO_MANY_ITEMS
    assert count == 0
    mock_add.assert_not_called()


async def test_append_album_of_two_to_eight_photo_post_allowed() -> None:
    """8 фото + альбом из 2 → OK, ровно 10 вложений."""
    import services.media_append as m

    submission = make_submission(sub_id=1, media=_photos(8))
    session = AsyncMock()

    with patch.object(m, "add_media", AsyncMock()) as mock_add:
        result, count = await m.append_media_to_submission(
            session,
            submission,
            [("fid8", "fuid8", "photo"), ("fid9", "fuid9", "photo")],
        )

    assert result == m.AppendResult.OK
    assert count == 2
    assert mock_add.await_count == 2


# ── _finalize_append: ответ модератору без коммита ──────────────────


async def test_finalize_append_too_many_answers_without_commit() -> None:
    """Альбом не влезает в лимит: ответ с current/adding, коммита нет."""
    import services.media_append as m

    group_id = "g1"
    sub_id = 42
    first = make_message(
        message_id=1,
        media_group_id=group_id,
        photo=make_photo_sizes(("fid", "fuid")),
    )
    session = AsyncMock()
    sf = FakeSessionFactory(session)
    sub = make_submission(sub_id=sub_id, media=_photos(10, submission_id=sub_id))

    m.append_albums.messages[group_id] = [first]
    m.append_albums.locks[group_id] = asyncio.Lock()
    m.append_albums.timestamps[group_id] = time.monotonic()
    m._append_sub_ids[group_id] = sub_id
    m._append_done[group_id] = asyncio.Event()

    with (
        patch("asyncio.sleep", AsyncMock()),
        patch.object(
            m,
            "append_media_to_submission",
            AsyncMock(return_value=(m.AppendResult.TOO_MANY_ITEMS, 0)),
        ),
        patch(
            "services.edit_lock.get_active_lock",
            AsyncMock(return_value=MagicMock(moderator_id=7)),
        ),
        patch.object(m, "get_submission_with_user", AsyncMock(return_value=sub)),
    ):
        await m._finalize_append(group_id, sf, sub_id, moderator_id=7)

    first.answer.assert_awaited_once_with(
        messages.MEDIA_TOO_MANY_ITEMS.format(
            limit=m.MAX_MEDIA_GROUP_ITEMS, current=10, adding=1
        )
    )
    session.commit.assert_not_awaited()


# ── handle_adding_single_media: ветка TOO_MANY_ITEMS ────────────────


async def test_single_media_too_many_responds_and_skips_commit(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState({"sub_id": 5})
    sub = make_submission(sub_id=5, status="pending", media=_photos(10, submission_id=5))
    message = make_message(photo=make_photo_sizes(("fid", "fuid")))

    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(media, "get_submission_with_user", AsyncMock(return_value=sub))
    monkeypatch.setattr(media, "extract_media_info", lambda m: ("fid", "fuid", "photo"))
    append_mock = AsyncMock(return_value=(AppendResult.TOO_MANY_ITEMS, 0))
    monkeypatch.setattr(media.media_append, "append_media_to_submission", append_mock)

    await media.handle_adding_single_media(message, session, state, make_user())

    append_mock.assert_awaited_once()
    message.answer.assert_awaited_once_with(
        messages.MEDIA_TOO_MANY_ITEMS.format(
            limit=media.media_append.MAX_MEDIA_GROUP_ITEMS, current=10, adding=1
        )
    )
    session.commit.assert_not_awaited()
    assert "media_added_message_ids" not in state.data


# ── одиночное добавление и финализация альбома не пересекаются ──────


async def test_single_and_album_append_do_not_exceed_limit(monkeypatch) -> None:
    """8 фото + одиночное фото + альбом из 2 одновременно → не больше 10 вложений."""
    import services.media_append as m

    sub_id = 9
    committed = _photos(8, submission_id=sub_id)
    single_session = AsyncMock()
    album_session = AsyncMock()
    pending: dict[int, list] = {id(single_session): [], id(album_session): []}

    def _make_commit(sess):
        async def _commit() -> None:
            committed.extend(pending[id(sess)])
            pending[id(sess)].clear()
        return _commit

    single_session.commit.side_effect = _make_commit(single_session)
    album_session.commit.side_effect = _make_commit(album_session)

    async def fake_get_submission(session, _sub_id):
        snapshot = list(committed)
        # уступаем цикл, чтобы второй путь успел прочитать те же строки
        for _ in range(5):
            await asyncio.sleep(0)
        return make_submission(sub_id=sub_id, status="pending", media=snapshot)

    async def fake_add_media(session, *, submission_id, file_id, file_unique_id, media_type, sort_order):
        pending[id(session)].append(
            make_media(
                media_id=100 + sort_order, submission_id=submission_id,
                file_id=file_id, file_unique_id=file_unique_id, sort_order=sort_order,
            )
        )

    monkeypatch.setattr(m.append_albums, "wait", 0)
    monkeypatch.setattr(m, "add_media", fake_add_media)
    monkeypatch.setattr(m, "get_submission_with_user", fake_get_submission)
    monkeypatch.setattr(media, "get_submission_with_user", fake_get_submission)
    monkeypatch.setattr(edit_lock, "extend_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(
        "services.edit_lock.get_active_lock",
        AsyncMock(return_value=MagicMock(moderator_id=7)),
    )
    monkeypatch.setattr(media, "extract_media_info", lambda msg_: ("sfid", "sfuid", "photo"))

    group_id = "g-race"
    album = [
        make_message(message_id=10 + i, media_group_id=group_id,
                     photo=make_photo_sizes((f"afid{i}", f"afuid{i}")))
        for i in range(2)
    ]
    m.append_albums.messages[group_id] = album
    m.append_albums.locks[group_id] = asyncio.Lock()
    m.append_albums.timestamps[group_id] = time.monotonic()
    m._append_sub_ids[group_id] = sub_id
    m._append_done[group_id] = asyncio.Event()

    single_msg = make_message(photo=make_photo_sizes(("sfid", "sfuid")))
    await asyncio.gather(
        m._finalize_append(group_id, FakeSessionFactory(album_session), sub_id, moderator_id=7),
        media.handle_adding_single_media(
            single_msg, single_session, FakeState({"sub_id": sub_id}), make_user()
        ),
    )

    assert len(committed) <= m.MAX_MEDIA_GROUP_ITEMS
    assert len(committed) == 9 or len(committed) == 10
