"""Unit tests: a post whose channel state is unknown is never published twice.

``publisher.publish_post`` raises ``PublishStateUnknownError`` when the channel
send may have succeeded but the DB write could not be confirmed. The scheduler
must take the row out of the live set (``dead_at``) instead of retrying, and
``recover_scheduled_jobs`` must not re-schedule dead rows on the next start.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import pytest

import core.messages as msg
from core.exceptions import PublishStateUnknownError
from services import scheduler
from tests.helpers import FakeSessionFactory, make_bot, make_publication


@pytest.fixture()
def mock_scheduler(monkeypatch):
    """Provide a Mock as services.scheduler.scheduler for unit tests."""
    mock = Mock()
    monkeypatch.setattr(scheduler, "scheduler", mock)
    return mock


async def test_publish_state_unknown_marks_dead_and_notifies(
    monkeypatch, mock_scheduler,
) -> None:
    monkeypatch.setattr(
        scheduler, "publish_post",
        AsyncMock(side_effect=PublishStateUnknownError(1, 2)),
    )
    session = AsyncMock()
    factory = FakeSessionFactory(session)
    mark_dead = AsyncMock(return_value=True)
    notify_admins_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "mark_publication_dead", mark_dead)
    monkeypatch.setattr(scheduler, "notify_admins", notify_admins_mock)

    await scheduler._publish_job(1, 2, make_bot(), factory)

    # No retry: the post may already be in the channel.
    mock_scheduler.add_job.assert_not_called()
    # The dead mark is written in its own short session and committed.
    mark_dead.assert_awaited_once_with(session, 1)
    session.commit.assert_awaited_once()
    # Admins are told in a separate session with their own message.
    notify_admins_mock.assert_awaited_once()
    assert notify_admins_mock.call_args.kwargs["actor"] is None
    assert notify_admins_mock.call_args.kwargs["action_text"] == (
        msg.ADMIN_NOTIFY_PUBLISH_STATE_UNKNOWN.format(sub_id=2)
    )


async def test_publish_state_unknown_survives_mark_dead_failure(
    monkeypatch, caplog, mock_scheduler,
) -> None:
    """If the DB write fails too, the job logs it and still warns admins."""
    monkeypatch.setattr(
        scheduler, "publish_post",
        AsyncMock(side_effect=PublishStateUnknownError(1, 2)),
    )
    session = AsyncMock()
    factory = FakeSessionFactory(session)
    mark_dead = AsyncMock(side_effect=RuntimeError("db down"))
    notify_admins_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "mark_publication_dead", mark_dead)
    monkeypatch.setattr(scheduler, "notify_admins", notify_admins_mock)

    with caplog.at_level("ERROR"):
        await scheduler._publish_job(1, 2, make_bot(), factory)

    mock_scheduler.add_job.assert_not_called()
    session.commit.assert_not_awaited()
    assert "Не удалось пометить публикацию [pub:1] мёртвой" in caplog.text
    notify_admins_mock.assert_awaited_once()
    assert notify_admins_mock.call_args.kwargs["action_text"] == (
        msg.ADMIN_NOTIFY_PUBLISH_STATE_UNKNOWN.format(sub_id=2)
    )


async def test_recover_skips_dead_publications(monkeypatch) -> None:
    """Dead rows — overdue-past and unknown-state future ones alike — get no job."""
    now = datetime.now(timezone.utc)
    past_dead = make_publication(
        pub_id=3, submission_id=30, publish_at=now - timedelta(hours=1),
    )
    future_dead = make_publication(
        pub_id=4, submission_id=40, publish_at=now + timedelta(hours=1),
    )
    past_dead.dead_at = now
    future_dead.dead_at = now
    live_pub = make_publication(
        pub_id=5, submission_id=50, publish_at=now + timedelta(hours=2),
    )

    session = AsyncMock()
    factory = FakeSessionFactory(session)
    monkeypatch.setattr(
        scheduler,
        "get_unpublished_publications",
        AsyncMock(return_value=[past_dead, future_dead, live_pub]),
    )
    schedule_post = Mock()
    mark_dead = AsyncMock(return_value=True)
    notify_admins_mock = AsyncMock()
    monkeypatch.setattr(scheduler, "schedule_post", schedule_post)
    monkeypatch.setattr(scheduler, "mark_publication_dead", mark_dead)
    monkeypatch.setattr(scheduler, "notify_admins", notify_admins_mock)

    await scheduler.recover_scheduled_jobs(make_bot(), factory)

    # Only the live publication is re-scheduled — dead rows are not touched.
    schedule_post.assert_called_once()
    assert schedule_post.call_args.args[0] == 5
    mark_dead.assert_not_awaited()
    notify_admins_mock.assert_not_awaited()
