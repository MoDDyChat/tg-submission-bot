"""Integration tests for the last-admin guard under concurrent demotions.

Two admins demote each other in parallel: ``remove_moderator`` clears
``is_admin`` as well, so both calls run through the advisory lock + admin
count. Exactly one may succeed — the loser sees a single remaining admin and
raising ``CannotRemoveLastAdminError`` — so the admin roster never empties.

Requires TEST_DATABASE_URL pointing at a real PostgreSQL database.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from core.exceptions import CannotRemoveLastAdminError
from db.models import User
from db.queries import count_admins, get_or_create_user, set_roles
from services import roles

pytestmark = pytest.mark.integration

# Outside MODERATOR_IDS/ADMIN_IDS of the test config, so no break-glass
# protection kicks in and the guard is exercised for real.
_ADMIN_A_TELEGRAM_ID = 8901
_ADMIN_B_TELEGRAM_ID = 8902


async def _create_admin(session, telegram_id: int, username: str) -> User:
    user, _ = await get_or_create_user(session, telegram_id, username, username)
    await set_roles(
        session,
        user.id,
        is_moderator=True,
        is_admin=True,
        granted_by=None,
        granted_at=datetime.now(tz=timezone.utc),
    )
    return user


@pytest.mark.asyncio
async def test_two_admins_cannot_demote_each_other_simultaneously(
    db_session, integration_engine,
) -> None:
    admin_a = await _create_admin(db_session, _ADMIN_A_TELEGRAM_ID, "admin_a")
    admin_b = await _create_admin(db_session, _ADMIN_B_TELEGRAM_ID, "admin_b")
    await db_session.commit()
    assert await count_admins(db_session) == 2

    factory = async_sessionmaker(integration_engine, expire_on_commit=False)

    async def demote(actor_id: int, target_id: int) -> None:
        async with factory() as session:
            actor = await session.get(User, actor_id)
            target = await session.get(User, target_id)
            try:
                await roles.remove_moderator(session, AsyncMock(), actor=actor, target=target)
            except Exception:
                await session.rollback()
                raise
            await session.commit()

    results = await asyncio.gather(
        demote(admin_a.id, admin_b.id),
        demote(admin_b.id, admin_a.id),
        return_exceptions=True,
    )

    failures = [result for result in results if isinstance(result, BaseException)]
    assert len(failures) == 1
    assert isinstance(failures[0], CannotRemoveLastAdminError)

    # The demotion that won committed; the remaining admin lost neither flag.
    if isinstance(results[0], BaseException):
        remaining, removed = admin_b, admin_a
    else:
        remaining, removed = admin_a, admin_b
    await db_session.refresh(remaining)
    await db_session.refresh(removed)

    assert remaining.is_admin is True
    assert remaining.is_moderator is True
    assert removed.is_admin is False
    assert removed.is_moderator is False
    assert await count_admins(db_session) >= 1
