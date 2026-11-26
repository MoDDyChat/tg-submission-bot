"""cleanup_edit_locks_job delegates card repainting to roles.repaint_released_cards."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from db.models import EditLock
from services import scheduler
from tests.helpers import FakeSessionFactory, make_bot


def _lock(resource_type: str, resource_id: str) -> EditLock:
    lock = EditLock()
    lock.resource_type = resource_type
    lock.resource_id = resource_id
    return lock


def _submission(sub_id: int = 5, user_id: int = 7) -> MagicMock:
    sub = MagicMock()
    sub.id = sub_id
    sub.user.id = user_id
    return sub


async def test_cleanup_job_repaints_only_valid_submission_locks() -> None:
    """Junk and non-submission locks are skipped; the valid one is repainted once."""
    session = AsyncMock()
    factory = FakeSessionFactory(session)
    bot = make_bot()
    sub = _submission()
    locks = [
        _lock("submission", "5"),
        _lock("management", "presets"),
        _lock("submission", "abc"),
    ]

    with (
        patch("services.edit_lock.cleanup_expired_locks", AsyncMock(return_value=locks)) as cleanup,
        patch("db.queries.get_submission_with_user", AsyncMock(return_value=sub)) as get_sub,
        patch("services.topics.update_submission_card", AsyncMock()) as update_card,
        patch("services.topics.request_topic_title_sync", AsyncMock()) as sync_title,
    ):
        await scheduler.cleanup_edit_locks_job(bot, factory)

    cleanup.assert_awaited_once_with(session)
    get_sub.assert_awaited_once_with(session, 5)
    update_card.assert_awaited_once_with(bot, session, sub)
    sync_title.assert_awaited_once_with(session, 7)
    # One commit for the cleanup transaction, one for the repainted card.
    assert session.commit.await_count == 2


async def test_cleanup_job_skips_repaint_when_submission_is_gone() -> None:
    """A lock whose submission no longer exists still commits the card session."""
    session = AsyncMock()
    factory = FakeSessionFactory(session)
    bot = make_bot()

    with (
        patch(
            "services.edit_lock.cleanup_expired_locks",
            AsyncMock(return_value=[_lock("submission", "5")]),
        ),
        patch("db.queries.get_submission_with_user", AsyncMock(return_value=None)) as get_sub,
        patch("services.topics.update_submission_card", AsyncMock()) as update_card,
        patch("services.topics.request_topic_title_sync", AsyncMock()) as sync_title,
    ):
        await scheduler.cleanup_edit_locks_job(bot, factory)

    get_sub.assert_awaited_once_with(session, 5)
    update_card.assert_not_awaited()
    sync_title.assert_not_awaited()
    assert session.commit.await_count == 2


async def test_cleanup_job_delegates_repainting_to_roles_helper() -> None:
    """The job owns the cleanup transaction only; the shared helper does the rest."""
    session = AsyncMock()
    factory = FakeSessionFactory(session)
    bot = make_bot()
    locks = [_lock("submission", "5")]
    repaint = AsyncMock()

    with (
        patch("services.edit_lock.cleanup_expired_locks", AsyncMock(return_value=locks)),
        patch("services.roles.repaint_released_cards", repaint),
    ):
        await scheduler.cleanup_edit_locks_job(bot, factory)

    repaint.assert_awaited_once_with(bot, factory, locks)
