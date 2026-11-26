"""Integration: an unknown publish state leaves a dead row that recovery skips.

Requires TEST_DATABASE_URL pointing at a real PostgreSQL database.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

import core.messages as msg
from core.exceptions import PublishStateUnknownError
from db.models import Publication
from db.queries import (
    create_publication,
    create_submission,
    get_or_create_user,
    mark_publication_dead,
    update_submission_status,
)
from services import scheduler
from tests.helpers import make_bot

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_publish_state_unknown_marks_row_dead_and_recover_skips_it(
    db_session, integration_engine, monkeypatch,
) -> None:
    user, _ = await get_or_create_user(db_session, 9901, "artist", "Artist")
    sub = await create_submission(db_session, user.id, "Caption", [])
    await update_submission_status(db_session, sub.id, "scheduled")
    pub = await create_publication(
        db_session, sub.id, datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    await db_session.commit()

    bot = make_bot()
    factory = async_sessionmaker(integration_engine, expire_on_commit=False)
    monkeypatch.setattr(
        scheduler, "publish_post",
        AsyncMock(side_effect=PublishStateUnknownError(pub.id, sub.id)),
    )
    notify_admins_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "notify_admins", notify_admins_mock)

    await scheduler._publish_job(pub.id, sub.id, bot, factory)

    # The row is taken out of the live set: published_at stays NULL, dead_at is set.
    async with factory() as session:
        stored = await session.get(Publication, pub.id)
    assert stored is not None
    assert stored.published_at is None
    assert stored.dead_at is not None
    notify_admins_mock.assert_awaited_once()
    assert notify_admins_mock.call_args.kwargs["action_text"] == (
        msg.ADMIN_NOTIFY_PUBLISH_STATE_UNKNOWN.format(sub_id=sub.id)
    )

    # A second, live post must still be recovered — the skip is specific to dead rows.
    live_sub = await create_submission(db_session, user.id, "Live caption", [])
    await update_submission_status(db_session, live_sub.id, "scheduled")
    live_pub = await create_publication(
        db_session, live_sub.id, datetime.now(timezone.utc) + timedelta(hours=2),
    )
    await db_session.commit()

    mock_scheduler = Mock()
    monkeypatch.setattr(scheduler, "scheduler", mock_scheduler)
    notify_admins_mock.reset_mock()

    await scheduler.recover_scheduled_jobs(bot, factory)

    scheduled_ids = [call.kwargs["id"] for call in mock_scheduler.add_job.call_args_list]
    assert f"pub_{live_pub.id}" in scheduled_ids
    assert f"pub_{pub.id}" not in scheduled_ids
    # The already-dead row is not re-reported as newly dead.
    notify_admins_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_job_after_dead_mark_does_not_send(
    db_session, integration_engine, monkeypatch,
) -> None:
    """A job still queued for a row already marked dead must not re-send the post."""
    user, _ = await get_or_create_user(db_session, 9902, "artist2", "Artist2")
    sub = await create_submission(db_session, user.id, "Caption", [])
    await update_submission_status(db_session, sub.id, "scheduled")
    pub = await create_publication(
        db_session, sub.id, datetime.now(timezone.utc) - timedelta(minutes=1),
    )
    await mark_publication_dead(db_session, pub.id)
    await db_session.commit()

    bot = make_bot()
    factory = async_sessionmaker(integration_engine, expire_on_commit=False)
    notify_admins_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "notify_admins", notify_admins_mock)

    await scheduler._publish_job(pub.id, sub.id, bot, factory)

    bot.send_message.assert_not_called()
    bot.send_photo.assert_not_called()
    bot.send_video.assert_not_called()
    bot.send_animation.assert_not_called()
    bot.send_document.assert_not_called()
    bot.send_media_group.assert_not_called()
    notify_admins_mock.assert_not_awaited()
    async with factory() as session:
        stored = await session.get(Publication, pub.id)
    assert stored is not None
    assert stored.published_at is None
    assert stored.dead_at is not None
