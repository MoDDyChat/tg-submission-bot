from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import make_url, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from db.models import Base

TRUNCATE_TABLES = (
    "messages",
    "publications",
    "submission_media",
    "submissions",
    "tag_presets",
    "tag_preset_sections",
    "users",
)


async def _truncate_all(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE "
                + ", ".join(TRUNCATE_TABLES)
                + " RESTART IDENTITY CASCADE"
            )
        )


def _worker_db_name(base: str, worker: str) -> str:
    """Name of a worker's database; PostgreSQL truncates identifiers past 63 bytes."""
    name = f"{base}_{worker}"
    if len(name) > 63:
        name = f"{name[:54]}_{hashlib.md5(name.encode()).hexdigest()[:8]}"
    return name


def _run_sql(database_url: str, *statements: str) -> None:
    async def _run() -> None:
        engine = create_async_engine(
            database_url, poolclass=NullPool, isolation_level="AUTOCOMMIT"
        )
        try:
            async with engine.connect() as conn:
                for statement in statements:
                    await conn.execute(text(statement))
        finally:
            await engine.dispose()

    # A thread of its own: the fixture may be set up while a test's event loop runs.
    with ThreadPoolExecutor(1) as pool:
        pool.submit(asyncio.run, _run()).result()


@pytest.fixture(scope="session")
def integration_db_url() -> Iterator[str]:
    """Engine-provided database URL; one database per worker under pytest-xdist.

    Tests truncate shared tables and the migration tests drop the whole schema,
    so two workers on one database would break each other.
    """
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("TEST_DATABASE_URL is not set; PostgreSQL integration tests are skipped.")
    worker = os.getenv("PYTEST_XDIST_WORKER")
    if not worker:
        yield url
        return

    parsed = make_url(url)
    name = _worker_db_name(parsed.database or "", worker)
    _run_sql(url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)', f'CREATE DATABASE "{name}"')
    yield parsed.set(database=name).render_as_string(hide_password=False)
    _run_sql(url, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
async def integration_engine(integration_db_url: str) -> AsyncEngine:
    """Function-scoped on purpose.

    pytest-asyncio runs every test in its own event loop (the default
    ``asyncio_default_fixture_loop_scope``), while asyncpg connections are bound
    to the loop that opened them. A session-scoped engine would keep a pool tied
    to the first test's loop and every later test would blow up with
    ``RuntimeError: Event loop is closed``.
    """
    engine = create_async_engine(integration_db_url, pool_pre_ping=True)
    yield engine
    await engine.dispose()


@pytest.fixture
async def db_session(integration_engine: AsyncEngine) -> AsyncSession:
    async with integration_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    await _truncate_all(integration_engine)

    session_factory = async_sessionmaker(integration_engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
        await session.rollback()

    await _truncate_all(integration_engine)
