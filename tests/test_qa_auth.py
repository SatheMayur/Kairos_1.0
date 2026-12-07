"""QA defect fixes: login throttling, session revocation, and fail-closed auth."""
import pytest
from httpx import AsyncClient, ASGITransport

from app.config import get_settings
from app.database import get_db
from app.models.user import User
from app.security import SESSION_COOKIE, create_session_value
from app.services.password import hash_password
from main import app


class _ExistingSession:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


@pytest.fixture
def auth_db(db_session, monkeypatch):
    """Point the login route and the auth middleware at the test database."""
    import app.database as database
    import app.security as security

    monkeypatch.setattr(database, "AsyncSessionLocal", lambda: _ExistingSession(db_session))
    security.reset_auth_state()
    yield db_session
    security.reset_auth_state()


async def _add_user(db, username="asha", role="ADMIN", active=True, password="correct-horse"):
    user = User(username=username, display_name=username.title(),
                password_hash=hash_password(password), role=role, is_active=active)
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


def _client_for(db, user, role=None):
    async def override_get_db():
        yield db

    app.dependency_overrides[get_db] = override_get_db
    cookie = create_session_value(user.username, user_id=user.id, role=role or user.role)
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                       headers={"Cookie": f"{SESSION_COOKIE}={cookie}"})


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    app.dependency_overrides.clear()


# ── Session revocation ───────────────────────────────────────────────────────

async def test_active_user_session_is_accepted(auth_db):
    user = await _add_user(auth_db)
    async with _client_for(auth_db, user) as ac:
        assert (await ac.get("/api/v1/users")).status_code == 200


async def test_deactivated_user_loses_access_immediately(auth_db):
    import app.security as security

    user = await _add_user(auth_db)
    async with _client_for(auth_db, user) as ac:
        assert (await ac.get("/api/v1/users")).status_code == 200
        user.is_active = False
        await auth_db.commit()
        security.reset_auth_state()
        assert (await ac.get("/api/v1/users")).status_code == 401


async def test_deactivating_through_the_api_takes_effect_on_the_next_request(auth_db):
    admin = await _add_user(auth_db, username="admin1")
    victim = await _add_user(auth_db, username="leaver", role="RECRUITER")
    async with _client_for(auth_db, victim) as victim_client:
        assert (await victim_client.get("/api/v1/jobs")).status_code == 200
        async with _client_for(auth_db, admin) as admin_client:
            resp = await admin_client.put(f"/api/v1/users/{victim.id}", json={"is_active": False})
            assert resp.status_code == 200
        assert (await victim_client.get("/api/v1/jobs")).status_code == 401


async def test_demoted_user_cannot_use_the_role_in_an_old_cookie(auth_db):
    user = await _add_user(auth_db, role="READ_ONLY")
    # Cookie was issued while the user was still an admin.
    async with _client_for(auth_db, user, role="ADMIN") as ac:
        assert (await ac.get("/api/v1/users")).status_code == 403


# ── Login throttling ─────────────────────────────────────────────────────────

async def _login(ac, username, password):
    return await ac.post("/login", data={"username": username, "password": password},
                         follow_redirects=False)


async def test_login_is_locked_after_five_wrong_passwords(auth_db):
    await _add_user(auth_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(5):
            assert (await _login(ac, "asha", "wrong")).status_code == 200
        blocked = await _login(ac, "asha", "wrong")
        assert blocked.status_code == 429
        # Even the right password is refused while the lock is on.
        assert (await _login(ac, "asha", "correct-horse")).status_code == 429


async def test_four_wrong_passwords_then_the_right_one_still_logs_in(auth_db):
    await _add_user(auth_db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(4):
            await _login(ac, "asha", "wrong")
        ok = await _login(ac, "asha", "correct-horse")
        assert ok.status_code == 303
        assert SESSION_COOKIE in ok.headers.get("set-cookie", "")


async def test_lock_on_one_username_does_not_block_another(auth_db):
    await _add_user(auth_db)
    await _add_user(auth_db, username="bina")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        for _ in range(6):
            await _login(ac, "asha", "wrong")
        assert (await _login(ac, "bina", "correct-horse")).status_code == 303


# ── Production must not run open ─────────────────────────────────────────────

async def test_production_without_owner_password_refuses_requests(db_session, monkeypatch):
    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    settings = get_settings()
    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "owner_password", "")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.get("/api/v1/candidates")).status_code == 503
