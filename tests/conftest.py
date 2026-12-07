"""Shared pytest fixtures."""
import asyncio
import os

# Tests must never reach a real database. A DATABASE_URL in the machine
# environment (or in .env) would otherwise be used by every code path that opens
# its own session instead of the in-memory fixture. Set before importing the app.
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///./.pytest_scratch.db"
os.environ.pop("DATABASE_URL_UNPOOLED", None)
os.environ.pop("VERCEL", None)

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from app.database import Base, get_db
from app.config import get_settings
from main import app

TEST_DB_URL = "sqlite+aiosqlite:///:memory:"


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.get_event_loop_policy().new_event_loop()
    yield loop
    loop.close()


@pytest_asyncio.fixture(scope="function")
async def db_session():
    from app.database import _import_models
    _import_models()                      # register every model so all tables are created
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with SessionLocal() as session:
        yield session
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


def _session_headers(username: str = "test-admin", user_id: int = 1, role: str = "ADMIN") -> dict:
    """Session cookie header for a given role (only when auth is configured)."""
    settings = get_settings()
    if not (settings.owner_auth_enabled and settings.owner_password):
        return {}
    from app.security import SESSION_COOKIE, create_session_value
    return {"Cookie": f"{SESSION_COOKIE}={create_session_value(username, user_id=user_id, role=role)}"}


def _make_client(db_session, role: str, username: str, user_id: int = 1):
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    return AsyncClient(
        transport=transport,
        base_url="http://test",
        headers=_session_headers(username, user_id=user_id, role=role),
    )


@pytest_asyncio.fixture(scope="function")
async def client(db_session):
    async with _make_client(db_session, "ADMIN", "test-admin") as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def recruiter_client(db_session):
    async with _make_client(db_session, "RECRUITER", "test-recruiter", user_id=2) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture(scope="function")
async def readonly_client(db_session):
    async with _make_client(db_session, "READ_ONLY", "test-viewer", user_id=3) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest.fixture
def mock_adapters():
    """Force the sourcing registry to mock adapters, regardless of .env settings.

    Production sets USE_MOCK_ADAPTERS=false (candidates arrive via CSV import), so
    without this the registry is empty and sourcing yields 0 candidates in tests.
    """
    from app.adapters import registry as reg
    reg._registry = reg.build_registry(use_mock=True)
    yield
    reg.reset_registry()
