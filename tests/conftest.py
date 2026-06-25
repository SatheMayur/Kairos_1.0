"""Shared pytest fixtures."""
import asyncio
import base64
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


@pytest_asyncio.fixture(scope="function")
async def client(db_session):
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    transport = ASGITransport(app=app)
    headers = {}
    settings = get_settings()
    if settings.owner_auth_enabled and settings.owner_password:
        token = base64.b64encode(
            f"{settings.owner_username}:{settings.owner_password}".encode("utf-8")
        ).decode("ascii")
        headers["Authorization"] = f"Basic {token}"
    async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as ac:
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
