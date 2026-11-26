"""Tests for services/dashboard.py — General-topic stats dashboard."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from services import dashboard, pinned_message
from utils.render import checksum


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_system_message(key: str, chat_id: int, message_id: int, payload: dict | None = None):
    """Build a minimal fake system_message row."""
    row = MagicMock()
    row.key = key
    row.chat_id = chat_id
    row.message_id = message_id
    row.payload = payload or {}
    return row


def _make_lock(resource_type: str, resource_id: str, moderator_id: int = 1):
    lock = MagicMock()
    lock.resource_type = resource_type
    lock.resource_id = resource_id
    lock.moderator_id = moderator_id
    return lock


class _SessionCtx:
    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeSessionFactory:
    def __init__(self, session) -> None:
        self._session = session

    def __call__(self):
        return _SessionCtx(self._session)


@pytest.fixture(autouse=True)
def _reset_dashboard_state(monkeypatch):
    """Each test starts with a clean dirty flag / last render time."""
    monkeypatch.setattr(dashboard, "_dirty", False)
    monkeypatch.setattr(dashboard, "_last_render_at", 0.0)


def _patch_counters(
    monkeypatch,
    *,
    status_counts: dict | None = None,
    dead: list | None = None,
    published_7d: int = 0,
    authors: tuple[int, int] = (0, 0),
    user=None,
) -> None:
    monkeypatch.setattr(
        dashboard, "count_submissions_by_status", AsyncMock(return_value=status_counts or {})
    )
    monkeypatch.setattr(dashboard, "list_dead_publications", AsyncMock(return_value=dead or []))
    monkeypatch.setattr(
        dashboard, "count_recent_publications", AsyncMock(return_value=published_7d)
    )
    monkeypatch.setattr(
        dashboard, "count_distinct_authors", AsyncMock(side_effect=list(authors))
    )
    monkeypatch.setattr(dashboard, "get_user_by_id", AsyncMock(return_value=user))


# ---------------------------------------------------------------------------
# Content tests
# ---------------------------------------------------------------------------


async def test_dashboard_text_has_correct_counters_and_empty_locks(monkeypatch) -> None:
    session = AsyncMock()
    locks_result = MagicMock()
    locks_result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=locks_result)

    _patch_counters(
        monkeypatch,
        status_counts={"pending": 3, "scheduled": 6, "published": 9, "rejected": 2},
        dead=[MagicMock(), MagicMock()],
        published_7d=7,
        authors=(5, 3),
    )

    text = await dashboard._build_dashboard_text(session)

    assert "<b>3</b>" in text  # pending
    assert "<b>4</b>" in text  # scheduled = 6 - 2 dead
    assert "С ошибкой: <b>2</b>" in text  # dead
    assert "7" in text  # published_7d
    assert "<b>20</b> (5 авторов)" in text  # total submitted = 3 + 6 + 9 + 2
    assert "<b>9</b> (3 автора)" in text  # total published
    assert "Сейчас никто ничего не редактирует" in text


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (0, "0 авторов"),
        (1, "1 автор"),
        (2, "2 автора"),
        (4, "4 автора"),
        (5, "5 авторов"),
        (11, "11 авторов"),
        (12, "12 авторов"),
        (21, "21 автор"),
        (22, "22 автора"),
        (111, "111 авторов"),
        (114, "114 авторов"),
    ],
)
def test_authors_label_picks_russian_plural(count: int, expected: str) -> None:
    assert dashboard._authors_label(count) == expected


async def test_dashboard_text_includes_locks_block(monkeypatch) -> None:
    session = AsyncMock()
    lock = _make_lock("submission", "42", moderator_id=1)
    locks_result = MagicMock()
    locks_result.scalars.return_value.all.return_value = [lock]
    session.execute = AsyncMock(return_value=locks_result)

    user = MagicMock()
    user.username = "moderator1"
    _patch_counters(monkeypatch, user=user)

    text = await dashboard._build_dashboard_text(session)

    assert "Сейчас в работе" in text
    assert "@moderator1" in text
    assert "#42" in text


async def test_locks_block_management_uses_section_label(monkeypatch) -> None:
    session = AsyncMock()
    lock = _make_lock("management", "presets", moderator_id=1)
    locks_result = MagicMock()
    locks_result.scalars.return_value.all.return_value = [lock]
    session.execute = AsyncMock(return_value=locks_result)

    user = MagicMock()
    user.username = "moderator1"
    monkeypatch.setattr(dashboard, "get_user_by_telegram_id", AsyncMock(return_value=user))

    block = await dashboard._build_locks_block(session)

    assert "Пресеты тегов" in block


async def test_locks_block_management_owner_looked_up_by_telegram_id(monkeypatch) -> None:
    """Management locks store telegram_id in moderator_id, not the DB id."""
    session = AsyncMock()
    lock = _make_lock("management", "presets", moderator_id=555)
    locks_result = MagicMock()
    locks_result.scalars.return_value.all.return_value = [lock]
    session.execute = AsyncMock(return_value=locks_result)

    right = MagicMock()
    right.username = "rightmod"
    by_telegram = AsyncMock(return_value=right)
    monkeypatch.setattr(dashboard, "get_user_by_telegram_id", by_telegram)

    wrong = MagicMock()
    wrong.username = "wrongmod"
    by_id = AsyncMock(return_value=wrong)
    monkeypatch.setattr(dashboard, "get_user_by_id", by_id)

    block = await dashboard._build_locks_block(session)

    by_telegram.assert_awaited_once_with(session, 555)
    by_id.assert_not_awaited()
    assert "@rightmod" in block
    assert "wrongmod" not in block


async def test_locks_block_submission_owner_looked_up_by_db_id(monkeypatch) -> None:
    """Submission locks keep resolving the owner through the internal DB id."""
    session = AsyncMock()
    lock = _make_lock("submission", "42", moderator_id=777)
    locks_result = MagicMock()
    locks_result.scalars.return_value.all.return_value = [lock]
    session.execute = AsyncMock(return_value=locks_result)

    owner = MagicMock()
    owner.username = "submod"
    by_id = AsyncMock(return_value=owner)
    monkeypatch.setattr(dashboard, "get_user_by_id", by_id)

    by_telegram = AsyncMock()
    monkeypatch.setattr(dashboard, "get_user_by_telegram_id", by_telegram)

    block = await dashboard._build_locks_block(session)

    by_id.assert_awaited_once_with(session, 777)
    by_telegram.assert_not_awaited()
    assert "@submod" in block
    assert "#42" in block


# ---------------------------------------------------------------------------
# Coalescing / job scheduling tests
# ---------------------------------------------------------------------------


async def test_two_requests_between_ticks_yield_one_render(monkeypatch) -> None:
    """Two request_dashboard() calls followed by one job tick → exactly one edit_message_text."""
    bot = AsyncMock()
    session = AsyncMock()
    session_factory = _FakeSessionFactory(session)

    existing = _make_system_message("general:stats", -100999, 7, {"checksum": "old"})
    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(
        dashboard, "_build_dashboard_text", AsyncMock(return_value="new dashboard text")
    )

    dashboard.request_dashboard()
    dashboard.request_dashboard()

    await dashboard.dashboard_render_job(bot, session_factory)

    bot.edit_message_text.assert_awaited_once()


async def test_tick_without_dirty_within_interval_makes_no_calls(monkeypatch) -> None:
    bot = AsyncMock()
    session = AsyncMock()
    session_factory = _FakeSessionFactory(session)

    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock())
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())

    loop_time = 100.0

    class _Loop:
        def time(self) -> float:
            return loop_time

    monkeypatch.setattr(dashboard.asyncio, "get_running_loop", lambda: _Loop())
    monkeypatch.setattr(dashboard, "_last_render_at", loop_time)
    monkeypatch.setattr(dashboard, "_dirty", False)

    await dashboard.dashboard_render_job(bot, session_factory)

    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_unchanged_checksum_makes_no_telegram_call(monkeypatch) -> None:
    bot = AsyncMock()
    session = AsyncMock()

    text = "same text"
    cs = checksum(text)
    existing = _make_system_message("general:stats", -100999, 7, {"checksum": cs})

    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=existing))
    monkeypatch.setattr(dashboard, "_build_dashboard_text", AsyncMock(return_value=text))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())

    await dashboard._render_dashboard_inner(bot, session)

    bot.edit_message_text.assert_not_awaited()
    bot.send_message.assert_not_awaited()


async def test_message_not_modified_records_checksum(monkeypatch) -> None:
    from aiogram.exceptions import TelegramAPIError

    bot = AsyncMock()
    session = AsyncMock()

    existing = _make_system_message("general:stats", -100999, 7, {"checksum": "old"})
    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=existing))
    monkeypatch.setattr(dashboard, "_build_dashboard_text", AsyncMock(return_value="new text"))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    api_error = TelegramAPIError(method=MagicMock(), message="message is not modified")
    bot.edit_message_text.side_effect = api_error

    await dashboard._render_dashboard_inner(bot, session)

    upsert.assert_awaited_once()
    assert upsert.call_args.kwargs["payload"]["checksum"] == checksum("new text")


async def test_pin_failure_still_records_message_id(monkeypatch) -> None:
    """A group without pin rights still gets the dashboard — the record is what matters."""
    from aiogram.exceptions import TelegramBadRequest

    from tests.helpers import make_bot

    bot = make_bot()
    bot.pin_chat_message.side_effect = TelegramBadRequest(
        method=MagicMock(), message="not enough rights to pin a message"
    )
    session = AsyncMock()

    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=None))
    monkeypatch.setattr(dashboard, "_build_dashboard_text", AsyncMock(return_value="dash text"))
    upsert = AsyncMock()
    monkeypatch.setattr(pinned_message, "upsert_system_message", upsert)

    await dashboard._render_dashboard_inner(bot, session)

    sent = bot.send_message.return_value
    upsert.assert_awaited_once()
    assert upsert.call_args.args[0] is session
    assert upsert.call_args.args[1] == "general:stats"
    assert upsert.call_args.args[3] == sent.message_id
    assert upsert.call_args.kwargs["payload"] == {"checksum": checksum("dash text")}


async def test_second_render_edits_recorded_message_instead_of_resending(monkeypatch) -> None:
    """The id written on creation is reused: the next pass edits, never sends a duplicate."""
    from tests.helpers import make_bot

    bot = make_bot()
    session = AsyncMock()
    recorded: dict = {}

    async def _upsert(session_, key, chat_id, message_id, payload=None):
        recorded.update(key=key, chat_id=chat_id, message_id=message_id, payload=payload)

    monkeypatch.setattr(pinned_message, "upsert_system_message", _upsert)
    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=None))
    monkeypatch.setattr(dashboard, "_build_dashboard_text", AsyncMock(return_value="v1"))

    await dashboard._render_dashboard_inner(bot, session)

    bot.send_message.assert_awaited_once()
    bot.edit_message_text.assert_not_awaited()
    assert recorded["key"] == "general:stats"

    existing = _make_system_message(
        recorded["key"], recorded["chat_id"], recorded["message_id"], recorded["payload"]
    )
    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=existing))
    monkeypatch.setattr(dashboard, "_build_dashboard_text", AsyncMock(return_value="v2"))
    bot.send_message.reset_mock()

    await dashboard._render_dashboard_inner(bot, session)

    bot.send_message.assert_not_awaited()
    bot.edit_message_text.assert_awaited_once()
    assert bot.edit_message_text.call_args.kwargs["message_id"] == recorded["message_id"]


async def test_force_self_heal_redraws_locks_block_without_request(monkeypatch) -> None:
    """Lock changes without request_dashboard(); FORCE_RENDER_INTERVAL elapsed → job redraws anyway."""
    bot = AsyncMock()
    session = AsyncMock()
    session_factory = _FakeSessionFactory(session)

    existing = _make_system_message("general:stats", -100999, 7, {"checksum": "old"})
    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(
        dashboard, "_build_dashboard_text", AsyncMock(return_value="text with new lock")
    )

    loop_time = 1000.0

    class _Loop:
        def time(self) -> float:
            return loop_time

    monkeypatch.setattr(dashboard.asyncio, "get_running_loop", lambda: _Loop())
    monkeypatch.setattr(dashboard, "_last_render_at", loop_time - dashboard._FORCE_RENDER_INTERVAL)
    monkeypatch.setattr(dashboard, "_dirty", False)

    await dashboard.dashboard_render_job(bot, session_factory)

    bot.edit_message_text.assert_awaited_once()


# ---------------------------------------------------------------------------
# Merged legend block (the General topic keeps a single pin)
# ---------------------------------------------------------------------------


async def test_dashboard_text_appends_legend(monkeypatch) -> None:
    session = AsyncMock()
    locks_result = MagicMock()
    locks_result.scalars.return_value.all.return_value = []
    session.execute = AsyncMock(return_value=locks_result)
    _patch_counters(monkeypatch)

    text = await dashboard._build_dashboard_text(session, "ЛЕГЕНДА-БЛОК")

    assert text.index("Сводка предложки") < text.index("ЛЕГЕНДА-БЛОК")


async def test_render_includes_legend_from_status_config(monkeypatch) -> None:
    """The rendered message carries stats and legend together, in one edit."""
    bot = AsyncMock()
    bot.me = AsyncMock(return_value=MagicMock(username="thebot"))
    session = AsyncMock()

    existing = _make_system_message("general:stats", -100999, 7, {"checksum": "old"})
    monkeypatch.setattr(dashboard, "get_system_message", AsyncMock(return_value=existing))
    monkeypatch.setattr(pinned_message, "upsert_system_message", AsyncMock())
    monkeypatch.setattr(dashboard, "build_topic_nav_legend", lambda username: f"ЛЕГЕНДА {username}")
    monkeypatch.setattr(dashboard, "_build_dashboard_text", AsyncMock(return_value="stats+legend"))

    await dashboard.render_dashboard(bot, session, force=True)

    assert dashboard._build_dashboard_text.await_args.args[1] == "ЛЕГЕНДА thebot"
    bot.edit_message_text.assert_awaited_once()
