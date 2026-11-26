"""Integration: scheduled publications send the caption as it is at publish time.

The channel text must come from ``submissions.caption``, not from a snapshot
taken when the publication was scheduled, so a moderator edit made afterwards
reaches the channel. Covers both a job that fires directly and one recovered
from the DB on restart.

Requires TEST_DATABASE_URL pointing at a real PostgreSQL database.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.config import config
from db.models import Publication
from db.queries import (
    create_publication,
    create_submission,
    get_or_create_user,
    update_submission_status,
)
from services import publisher, scheduler
from tests.helpers import make_bot, make_sent_message

pytestmark = pytest.mark.integration


def _silence_publish_side_effects(monkeypatch) -> None:
    """Stub the Telegram/topic work that runs around the channel send itself."""
    monkeypatch.setattr(publisher.topics_svc, "finalize_submission_card", AsyncMock())
    monkeypatch.setattr(publisher.topics_svc, "request_topic_title_sync", AsyncMock())
    monkeypatch.setattr(publisher.topic_notifications, "notify_published", AsyncMock())
    monkeypatch.setattr(publisher, "_render_schedule", AsyncMock())


async def _scheduled_submission(
    session, telegram_id: int, old_caption: str, new_caption: str,
):
    user, _ = await get_or_create_user(session, telegram_id, "artist", "Artist")
    sub = await create_submission(session, user.id, old_caption, [])
    await update_submission_status(session, sub.id, "scheduled")
    pub = await create_publication(
        session, sub.id, datetime.now(timezone.utc) + timedelta(hours=1),
    )
    await session.commit()

    # The moderator edits the caption after the publication was scheduled.
    sub.caption = new_caption
    await session.commit()
    return sub, pub


def _channel_texts(bot) -> list[str]:
    return [
        call.args[1]
        for call in bot.send_message.call_args_list
        if len(call.args) >= 2 and call.args[0] == config.channel_id
    ]


async def _assert_published_once(db_session, factory, pub_id: int) -> None:
    async with factory() as session:
        stored = await session.get(Publication, pub_id)
    assert stored is not None
    assert stored.published_at is not None


@pytest.mark.asyncio
async def test_publish_job_uses_caption_edited_after_scheduling(
    db_session, integration_engine, monkeypatch,
) -> None:
    new_caption = "New <b>caption</b>"
    sub, pub = await _scheduled_submission(db_session, 7711, "Old caption", new_caption)
    factory = async_sessionmaker(integration_engine, expire_on_commit=False)
    _silence_publish_side_effects(monkeypatch)

    bot = make_bot()
    bot.send_message.return_value = make_sent_message(777, chat_id=config.channel_id)

    await scheduler._publish_job(pub.id, sub.id, bot, factory)

    channel_texts = _channel_texts(bot)
    assert channel_texts, "the post was not sent to the channel"
    assert new_caption in channel_texts[0]
    assert "Old caption" not in channel_texts[0]
    await _assert_published_once(db_session, factory, pub.id)


@pytest.mark.asyncio
async def test_recovered_job_uses_caption_edited_after_scheduling(
    db_session, integration_engine, monkeypatch,
) -> None:
    new_caption = "Recovered <i>caption</i>"
    sub, pub = await _scheduled_submission(db_session, 7712, "Stale caption", new_caption)
    factory = async_sessionmaker(integration_engine, expire_on_commit=False)
    _silence_publish_side_effects(monkeypatch)

    bot = make_bot()
    bot.send_message.return_value = make_sent_message(778, chat_id=config.channel_id)

    mock_scheduler = Mock()
    monkeypatch.setattr(scheduler, "scheduler", mock_scheduler)

    await scheduler.recover_scheduled_jobs(bot, factory)

    mock_scheduler.add_job.assert_called_once()
    job_call = mock_scheduler.add_job.call_args
    job_func = job_call.args[0]
    await job_func(*job_call.kwargs["args"])

    channel_texts = _channel_texts(bot)
    assert channel_texts, "the recovered post was not sent to the channel"
    assert new_caption in channel_texts[0]
    assert "Stale caption" not in channel_texts[0]
    await _assert_published_once(db_session, factory, pub.id)
