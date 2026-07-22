"""ensure_schema()'s migration battery must survive a simulated serverless cold
start without re-running — this is what actually broke on Vercel (Fluid Active
CPU exhausted because every cold start redid the full migration set, since the
old _schema_ready flag was in-process only). Tracked via a DB-persisted marker
in app_settings instead.

conftest.py's db_session fixture bypasses ensure_schema() entirely (it builds
its own engine and calls Base.metadata.create_all directly), so these tests
exercise app.database's real engine/marker functions against an isolated
temp-file SQLite DB instead of the shared fixture.
"""
import os

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import create_async_engine

import app.database as dbmod


@pytest_asyncio.fixture
async def isolated_engine(tmp_path, monkeypatch):
    db_path = tmp_path / "schema_marker_test.sqlite3"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", future=True)
    monkeypatch.setattr(dbmod, "engine", engine)
    monkeypatch.setattr(dbmod, "_is_postgres", False)
    monkeypatch.setattr(dbmod, "_schema_ready", False)
    yield engine
    await engine.dispose()


@pytest.mark.asyncio
async def test_fresh_db_has_no_marker(isolated_engine):
    assert await dbmod._get_schema_marker() is None


@pytest.mark.asyncio
async def test_ensure_schema_persists_marker(isolated_engine):
    await dbmod.ensure_schema()
    assert dbmod._schema_ready is True
    assert await dbmod._get_schema_marker() == dbmod.SCHEMA_VERSION


@pytest.mark.asyncio
async def test_simulated_cold_start_skips_migration(isolated_engine, monkeypatch):
    calls = {"n": 0}
    real_backfill = dbmod._ensure_interview_state_backfill

    async def counting_backfill():
        calls["n"] += 1
        await real_backfill()

    monkeypatch.setattr(dbmod, "_ensure_interview_state_backfill", counting_backfill)

    await dbmod.ensure_schema()
    assert calls["n"] == 1

    # A Vercel cold start = a brand-new process, which resets this in-memory
    # flag. The DB-persisted marker must still short-circuit the migration.
    dbmod._schema_ready = False
    await dbmod.ensure_schema()
    assert calls["n"] == 1, "migration re-ran on a simulated cold start"
    assert dbmod._schema_ready is True


@pytest.mark.asyncio
async def test_version_bump_forces_exactly_one_rerun(isolated_engine, monkeypatch):
    calls = {"n": 0}
    real_backfill = dbmod._ensure_interview_state_backfill

    async def counting_backfill():
        calls["n"] += 1
        await real_backfill()

    monkeypatch.setattr(dbmod, "_ensure_interview_state_backfill", counting_backfill)

    await dbmod.ensure_schema()
    assert calls["n"] == 1

    dbmod._schema_ready = False
    monkeypatch.setattr(dbmod, "SCHEMA_VERSION", "999-test-bump")
    await dbmod.ensure_schema()
    assert calls["n"] == 2
    assert await dbmod._get_schema_marker() == "999-test-bump"
