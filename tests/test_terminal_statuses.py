"""TERMINAL_STATUSES is declared once in db.models and imported everywhere else."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import db.models
from db.models import TERMINAL_STATUSES
from db.queries import (
    get_active_submissions,
    list_active_submissions_without_card,
    list_cards_for_reconcile,
)
from handlers.moderator import _helpers as moderator_helpers
from handlers.moderator import recover, view
from handlers import tag_wizard
from keyboards.moderator import topic_submission_card_kb
from services import media_append, topics

EXPECTED = frozenset({"published", "rejected", "cancelled"})


class _RecordingSession:
    """Session fake that records statements and returns empty results."""

    def __init__(self, rows: list | None = None) -> None:
        self.statements: list = []
        self._rows = list(rows or [])

    async def execute(self, stmt):
        self.statements.append(stmt)
        result = MagicMock()
        result.scalars.return_value.all.return_value = list(self._rows)
        result.scalar_one_or_none.return_value = None
        return result


def _expanding_status_params(stmt) -> list[list[str]]:
    """Values of the IN/NOT IN expanding bindparams of a compiled statement."""
    return [
        value
        for value in stmt.compile().params.values()
        if isinstance(value, list) and all(isinstance(v, str) for v in value)
    ]


def test_terminal_statuses_is_the_expected_frozenset() -> None:
    assert isinstance(TERMINAL_STATUSES, frozenset)
    assert TERMINAL_STATUSES == EXPECTED
    # Both sides of the boundary: every terminal status is in, working ones are not.
    for status in ("published", "rejected", "cancelled"):
        assert status in TERMINAL_STATUSES
    for status in ("pending", "scheduled", ""):
        assert status not in TERMINAL_STATUSES


def test_every_module_shares_the_single_constant() -> None:
    for module in (
        moderator_helpers,
        view,
        recover,
        tag_wizard,
        media_append,
        topics,
        db.models,
    ):
        assert module.TERMINAL_STATUSES is db.models.TERMINAL_STATUSES, module.__name__


async def test_get_active_submissions_passes_statuses_as_a_list() -> None:
    session = _RecordingSession()
    assert await get_active_submissions(session) == []
    assert _expanding_status_params(session.statements[0]) == [list(TERMINAL_STATUSES)]


async def test_list_active_submissions_without_card_passes_statuses_as_a_list() -> None:
    session = _RecordingSession()
    assert await list_active_submissions_without_card(session) == []
    assert _expanding_status_params(session.statements[0]) == [list(TERMINAL_STATUSES)]


async def test_list_cards_for_reconcile_passes_statuses_as_a_list() -> None:
    session = _RecordingSession()
    assert (
        await list_cards_for_reconcile(
            session, stale_terminal_cutoff=datetime.now(tz=timezone.utc)
        )
        == []
    )
    assert _expanding_status_params(session.statements[0]) == [list(TERMINAL_STATUSES)]


async def test_compute_topic_status_key_uses_terminal_statuses_for_both_filters() -> None:
    session = _RecordingSession()
    assert await topics.compute_topic_status_key(session, user_id=1) == "pending"
    # First statement filters active posts out, second selects terminal ones.
    assert len(session.statements) == 2
    for stmt in session.statements:
        assert _expanding_status_params(stmt) == [list(TERMINAL_STATUSES)]


async def test_resolve_card_lock_owner_skips_terminal_statuses_without_a_query() -> None:
    for status in ("published", "rejected", "cancelled"):
        submission = SimpleNamespace(id=1, status=status)
        assert await topics._resolve_card_lock_owner(None, submission) is None


async def test_resolve_card_lock_owner_queries_for_a_working_status() -> None:
    session = _RecordingSession()
    submission = SimpleNamespace(id=1, status="pending")
    assert await topics._resolve_card_lock_owner(session, submission) is None
    assert len(session.statements) == 1


def test_topic_card_keyboard_is_empty_for_terminal_statuses_only() -> None:
    for status in ("published", "rejected", "cancelled"):
        kb = topic_submission_card_kb(1, status, bot_username="bot")
        assert kb.inline_keyboard == []
    for status in ("pending", "scheduled"):
        kb = topic_submission_card_kb(1, status, bot_username="bot")
        assert len(kb.inline_keyboard) == 1
        assert "review_1" in kb.inline_keyboard[0][0].url
