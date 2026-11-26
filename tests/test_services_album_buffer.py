"""Tests for services/album_buffer.py."""

from __future__ import annotations

import asyncio
import time

from services.album_buffer import AlbumBuffer
from tests.helpers import make_message


def test_defaults_match_previous_waits() -> None:
    """The shared buffer keeps the intake/append timings."""
    buffer = AlbumBuffer()

    assert buffer.wait == 2.0
    assert buffer.ttl == 300.0


async def test_add_calls_on_first_once_per_group() -> None:
    """Three messages of one album start the finalizer exactly once."""
    buffer = AlbumBuffer()
    called: list[str] = []
    messages = [
        make_message(message_id=message_id, media_group_id="album")
        for message_id in (1, 2, 3)
    ]

    for message in messages:
        await buffer.add(message, called.append)

    assert called == ["album"]
    assert buffer.messages["album"] == messages
    assert isinstance(buffer.locks["album"], asyncio.Lock)
    assert "album" in buffer.timestamps


async def test_add_calls_on_first_before_appending() -> None:
    """on_first sees an empty group — the finalizer must not miss the messages."""
    buffer = AlbumBuffer()
    seen_lengths: list[int] = []

    await buffer.add(
        make_message(message_id=1, media_group_id="album"),
        lambda gid: seen_lengths.append(len(buffer.messages[gid])),
    )

    assert seen_lengths == [0]


async def test_add_new_group_after_take_calls_on_first_again() -> None:
    """A message arriving after take starts a fresh album for the same id."""
    buffer = AlbumBuffer()
    called: list[str] = []

    await buffer.add(make_message(message_id=1, media_group_id="album"), called.append)
    await buffer.take("album")
    await buffer.add(make_message(message_id=2, media_group_id="album"), called.append)

    assert called == ["album", "album"]
    assert [m.message_id for m in buffer.messages["album"]] == [2]


async def test_take_sorts_messages_by_id_and_clears_group_state() -> None:
    """take returns messages ordered by message_id and drops the group."""
    buffer = AlbumBuffer()
    newer = make_message(message_id=20, media_group_id="album")
    older = make_message(message_id=10, media_group_id="album")

    await buffer.add(newer, lambda gid: None)
    await buffer.add(older, lambda gid: None)

    taken = await buffer.take("album")

    assert [message.message_id for message in taken] == [10, 20]
    assert "album" not in buffer.messages
    assert "album" not in buffer.locks
    assert "album" not in buffer.timestamps


async def test_take_unknown_group_returns_empty_list() -> None:
    """take of a group that was never buffered is a no-op."""
    buffer = AlbumBuffer()

    assert await buffer.take("missing") == []
    assert buffer.messages == {}


def test_drop_stale_removes_only_groups_older_than_ttl(monkeypatch) -> None:
    """Groups younger than ttl survive; older ones are dropped with all state."""
    buffer = AlbumBuffer(ttl=100.0)
    now = time.monotonic()
    buffer.messages["expired"] = [make_message(media_group_id="expired")]
    buffer.locks["expired"] = asyncio.Lock()
    buffer.timestamps["expired"] = now - buffer.ttl - 50
    buffer.messages["fresh"] = [make_message(media_group_id="fresh")]
    buffer.locks["fresh"] = asyncio.Lock()
    buffer.timestamps["fresh"] = now - buffer.ttl + 50
    buffer.messages["boundary"] = [make_message(media_group_id="boundary")]
    buffer.locks["boundary"] = asyncio.Lock()
    buffer.timestamps["boundary"] = now - buffer.ttl
    monkeypatch.setattr(time, "monotonic", lambda: now)

    assert buffer.drop_stale() == ["expired"]
    assert "expired" not in buffer.messages
    assert "expired" not in buffer.locks
    assert "expired" not in buffer.timestamps
    assert "fresh" in buffer.messages
    assert "fresh" in buffer.locks
    assert "fresh" in buffer.timestamps
    assert "boundary" in buffer.messages
    assert "boundary" in buffer.locks
    assert "boundary" in buffer.timestamps


def test_clear_removes_every_group() -> None:
    """clear() wipes messages, locks and timestamps (tests / shutdown)."""
    buffer = AlbumBuffer()
    buffer.messages["album"] = [make_message(media_group_id="album")]
    buffer.locks["album"] = asyncio.Lock()
    buffer.timestamps["album"] = time.monotonic()

    buffer.clear()

    assert buffer.messages == {}
    assert buffer.locks == {}
    assert buffer.timestamps == {}
