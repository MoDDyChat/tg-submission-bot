"""Unit tests for the last-admin guard in ``remove_moderator``.

Demoting a moderator clears ``is_admin`` too, so the demotion is guarded by the
same advisory lock + admin count as ``revoke_admin``. These tests pin the
guard's placement (after both locks, before any write), its boundary
(``count_admins() <= 1``) and the handler's error path.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import core.messages as msg
from core.exceptions import CannotRemoveLastAdminError
from handlers.moderator import moderators
from keyboards.callbacks import ModeratorCB
from services import roles
from tests.helpers import FakeState, make_callback, make_user

_ADVISORY_SQL_MARKER = "pg_advisory_xact_lock"


def _actor() -> MagicMock:
    return make_user(user_id=9, telegram_id=90, username="mod")


def _admin_target() -> MagicMock:
    target = make_user(user_id=5, telegram_id=50, username="bob")
    target.is_moderator = True
    target.is_admin = True
    return target


def _ordered_session(admin_count: int = 2) -> tuple[AsyncMock, list[str]]:
    """Session mock recording SQL and row-lock calls in execution order."""
    order: list[str] = []
    result = MagicMock()
    result.fetchall.return_value = []
    result.scalar_one.return_value = admin_count

    async def _execute(statement, *args, **kwargs):
        sql = str(statement)
        order.append("advisory" if _ADVISORY_SQL_MARKER in sql else "sql")
        return result

    async def _refresh(target, **kwargs):
        order.append("refresh")
        return None

    session = AsyncMock()
    session.execute.side_effect = _execute
    session.refresh.side_effect = _refresh
    return session, order


# ── the guard itself ───────────────────────────────────────────────

async def test_demoting_last_admin_raises_and_writes_nothing() -> None:
    session, _ = _ordered_session()
    target = _admin_target()
    with (
        patch.object(roles, "count_admins", AsyncMock(return_value=1)) as count,
        patch.object(roles, "set_roles", AsyncMock()) as set_roles,
        patch.object(roles, "release_moderator_locks", AsyncMock()) as release,
    ):
        with pytest.raises(CannotRemoveLastAdminError):
            await roles.remove_moderator(session, AsyncMock(), actor=_actor(), target=target)

    count.assert_awaited_once_with(session)
    set_roles.assert_not_awaited()
    release.assert_not_awaited()
    # Only the advisory lock was executed — no invite burn, no role UPDATE.
    assert len(session.execute.call_args_list) == 1
    assert _ADVISORY_SQL_MARKER in str(session.execute.call_args_list[0].args[0])


async def test_demoting_admin_succeeds_when_another_admin_remains() -> None:
    session, _ = _ordered_session()
    target = _admin_target()
    with (
        patch.object(roles, "count_admins", AsyncMock(return_value=2)) as count,
        patch.object(roles, "set_roles", AsyncMock()) as set_roles,
        patch.object(roles, "release_moderator_locks", AsyncMock(return_value=[])),
    ):
        locks = await roles.remove_moderator(session, AsyncMock(), actor=_actor(), target=target)

    assert locks == []
    count.assert_awaited_once_with(session)
    set_roles.assert_awaited_once_with(
        session, 5,
        is_moderator=False, is_admin=False,
        granted_by=None, granted_at=None,
    )


async def test_locks_are_taken_in_revoke_admin_order() -> None:
    """Advisory lock, then the target row lock, then the admin count."""
    session, order = _ordered_session()

    async def _count(_session) -> int:
        order.append("count")
        return 2

    target = _admin_target()
    with (
        patch.object(roles, "count_admins", AsyncMock(side_effect=_count)),
        patch.object(roles, "set_roles", AsyncMock()),
        patch.object(roles, "release_moderator_locks", AsyncMock(return_value=[])),
    ):
        await roles.remove_moderator(session, AsyncMock(), actor=_actor(), target=target)

    assert order[:3] == ["advisory", "refresh", "count"]
    session.refresh.assert_awaited_once_with(target, with_for_update=True)
    first_sql = str(session.execute.call_args_list[0].args[0])
    assert _ADVISORY_SQL_MARKER in first_sql
    assert "roles_admin_mutation" in first_sql


async def test_non_admin_target_skips_the_admin_count() -> None:
    session, order = _ordered_session()
    target = make_user(user_id=5, telegram_id=50, username="bob")
    target.is_moderator = True
    target.is_admin = False
    with (
        patch.object(roles, "count_admins", AsyncMock(return_value=1)) as count,
        patch.object(roles, "set_roles", AsyncMock()) as set_roles,
        patch.object(roles, "release_moderator_locks", AsyncMock(return_value=[])),
    ):
        await roles.remove_moderator(session, AsyncMock(), actor=_actor(), target=target)

    count.assert_not_awaited()
    set_roles.assert_awaited_once()
    assert order[:2] == ["advisory", "refresh"]


# ── handler: last-admin error surfaces as an alert, nothing commits ─

async def test_confirm_remove_last_admin_alerts_without_commit(monkeypatch) -> None:
    session = AsyncMock()
    state = FakeState()
    db_user = make_user(user_id=2, telegram_id=202, username="chief")
    db_user.is_admin = True
    db_user.is_moderator = True
    callback = make_callback(from_user_id=202)
    target = _admin_target()

    notify = AsyncMock()
    repaint = AsyncMock()
    render = AsyncMock()
    monkeypatch.setattr(moderators, "_guard_management_lock", AsyncMock(return_value=True))
    monkeypatch.setattr(moderators, "get_user_by_id", AsyncMock(return_value=target))
    monkeypatch.setattr(
        moderators.roles,
        "remove_moderator",
        AsyncMock(side_effect=CannotRemoveLastAdminError()),
    )
    monkeypatch.setattr(moderators.roles, "notify_role_change", notify)
    monkeypatch.setattr(moderators.roles, "repaint_released_cards", repaint)
    monkeypatch.setattr(moderators, "_render_moderators_list", render)

    await moderators.handle_moderator_confirm_remove(
        callback, ModeratorCB(action="confirm_remove", user_id=5), session, state, db_user,
    )

    callback.answer.assert_awaited_once_with(
        msg.MODERATOR_LAST_ADMIN_FORBIDDEN, show_alert=True,
    )
    session.commit.assert_not_awaited()
    notify.assert_not_awaited()
    repaint.assert_not_awaited()
    render.assert_not_awaited()
