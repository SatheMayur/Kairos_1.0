"""RBAC tests — session format, role enforcement, seeding, machine-auth regression."""
import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.config import get_settings
from app.database import get_db
from main import app


@pytest.fixture
def auth_on(monkeypatch):
    """Force owner auth ON with known credentials for the duration of a test."""
    settings = get_settings()
    monkeypatch.setattr(settings, "owner_auth_enabled", True)
    monkeypatch.setattr(settings, "owner_password", "test-pass-123")
    monkeypatch.setattr(settings, "owner_username", "kirti")
    monkeypatch.setattr(settings, "secret_key", "test-secret-key")
    yield settings


def _client_with_role(db_session, role: str | None):
    """AsyncClient with a signed session cookie for the given role (None = no cookie)."""
    from app.security import SESSION_COOKIE, create_session_value

    async def override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = override_get_db
    headers = {}
    if role is not None:
        cookie = create_session_value("test-user", user_id=99, role=role)
        headers["Cookie"] = f"{SESSION_COOKIE}={cookie}"
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=headers)


# ── Session cookie format ────────────────────────────────────────────────────

def test_session_cookie_roundtrip(auth_on):
    from app.security import create_session_value, _valid_session

    cookie = create_session_value("priya", user_id=7, role="HR_MANAGER")
    user = _valid_session(cookie)
    assert user is not None
    assert user.username == "priya"
    assert user.user_id == 7
    assert user.role == "HR_MANAGER"


def test_session_cookie_accepts_enum_role(auth_on):
    """Regression: passing a UserRole enum must store 'ADMIN', not 'UserRole.ADMIN'."""
    from app.models.user import UserRole
    from app.security import create_session_value, _valid_session

    cookie = create_session_value("kirti", user_id=1, role=UserRole.ADMIN)
    user = _valid_session(cookie)
    assert user is not None
    assert user.role == "ADMIN"


def test_legacy_two_field_cookie_still_valid(auth_on):
    """Sessions issued before the RBAC upgrade (username|expires) must not be
    invalidated — they parse as an ADMIN session."""
    import base64
    import hashlib
    import hmac
    import time
    from app.security import _signing_secret, _valid_session

    def b64(data: bytes) -> str:
        return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")

    payload = f"kirti|{int(time.time()) + 3600}"
    sig = hmac.new(_signing_secret(), payload.encode(), hashlib.sha256).digest()
    cookie = f"{b64(payload.encode())}.{b64(sig)}"

    user = _valid_session(cookie)
    assert user is not None
    assert user.username == "kirti"
    assert user.role == "ADMIN"


def test_tampered_cookie_rejected(auth_on):
    from app.security import create_session_value, _valid_session

    cookie = create_session_value("priya", user_id=7, role="READ_ONLY")
    # Flip the role by rebuilding the payload without re-signing
    import base64
    payload_b64, sig_b64 = cookie.split(".", 1)
    payload = base64.urlsafe_b64decode(payload_b64 + "==").decode().replace("READ_ONLY", "ADMIN")
    forged = base64.urlsafe_b64encode(payload.encode()).decode().rstrip("=") + "." + sig_b64
    assert _valid_session(forged) is None


def test_expired_cookie_rejected(auth_on):
    import time
    from app.security import create_session_value, _valid_session, SESSION_TTL_SECONDS

    cookie = create_session_value("priya", user_id=7, role="ADMIN",
                                  now=int(time.time()) - SESSION_TTL_SECONDS - 10)
    assert _valid_session(cookie) is None


# ── Role enforcement on endpoints ────────────────────────────────────────────

@pytest.mark.asyncio
async def test_unauthenticated_gets_401(auth_on, db_session):
    async with _client_with_role(db_session, None) as ac:
        resp = await ac.get("/api/v1/candidates")
    app.dependency_overrides.clear()
    assert resp.status_code == 401


@pytest.mark.asyncio
async def test_readonly_can_read_but_not_write(auth_on, db_session):
    async with _client_with_role(db_session, "READ_ONLY") as ac:
        read = await ac.get("/api/v1/candidates")
        write = await ac.post("/api/v1/candidates", json={"name": "Blocked Person"})
    app.dependency_overrides.clear()
    assert read.status_code == 200
    assert write.status_code == 403


@pytest.mark.asyncio
async def test_recruiter_can_create_but_not_delete(auth_on, db_session):
    async with _client_with_role(db_session, "RECRUITER") as ac:
        create = await ac.post("/api/v1/candidates", json={"name": "Allowed Person", "phone": "9876543210"})
        assert create.status_code in (200, 201)
        cand_id = create.json()["id"]
        delete = await ac.delete(f"/api/v1/candidates/{cand_id}")
    app.dependency_overrides.clear()
    assert delete.status_code == 403


@pytest.mark.asyncio
async def test_hr_manager_can_delete(auth_on, db_session):
    async with _client_with_role(db_session, "HR_MANAGER") as ac:
        create = await ac.post("/api/v1/candidates", json={"name": "Temp Person", "phone": "9876543211"})
        assert create.status_code in (200, 201)
        cand_id = create.json()["id"]
        delete = await ac.delete(f"/api/v1/candidates/{cand_id}")
    app.dependency_overrides.clear()
    assert delete.status_code == 204


@pytest.mark.asyncio
async def test_users_api_is_admin_only(auth_on, db_session):
    async with _client_with_role(db_session, "HR_MANAGER") as ac:
        resp = await ac.get("/api/v1/users")
    app.dependency_overrides.clear()
    assert resp.status_code == 403

    async with _client_with_role(db_session, "ADMIN") as ac:
        resp = await ac.get("/api/v1/users")
    app.dependency_overrides.clear()
    assert resp.status_code == 200


@pytest.mark.asyncio
async def test_admin_can_create_user(auth_on, db_session):
    async with _client_with_role(db_session, "ADMIN") as ac:
        resp = await ac.post("/api/v1/users", json={
            "username": "priya",
            "display_name": "Priya Sharma",
            "password": "secret123",
            "role": "RECRUITER",
        })
        assert resp.status_code == 201, resp.text
        body = resp.json()
        assert body["username"] == "priya"
        assert body["role"] == "RECRUITER"
        assert "password" not in body and "password_hash" not in body

        dup = await ac.post("/api/v1/users", json={
            "username": "priya", "display_name": "Duplicate", "password": "secret123",
        })
    app.dependency_overrides.clear()
    assert dup.status_code == 409


# ── Admin seeding ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_admin_user_seeds_from_env(auth_on, db_session):
    from sqlalchemy import select
    from app.startup_seed import ensure_admin_user
    from app.models.user import User, UserRole
    from app.services.password import verify_password

    await ensure_admin_user(db_session)
    user = (await db_session.execute(select(User))).scalars().first()
    assert user is not None
    assert user.username == "kirti"
    assert user.role == UserRole.ADMIN
    assert verify_password("test-pass-123", user.password_hash)

    # Idempotent: second call must not create another user
    await ensure_admin_user(db_session)
    users = (await db_session.execute(select(User))).scalars().all()
    assert len(users) == 1


# ── Auth-disabled mode (regression) ──────────────────────────────────────────

@pytest.mark.asyncio
async def test_auth_disabled_gives_open_admin_access(monkeypatch, db_session):
    settings = get_settings()
    monkeypatch.setattr(settings, "owner_password", "")
    async with _client_with_role(db_session, None) as ac:
        read = await ac.get("/api/v1/candidates")
        write = await ac.post("/api/v1/candidates", json={"name": "Open Mode Person", "phone": "9876543212"})
    app.dependency_overrides.clear()
    assert read.status_code == 200
    assert write.status_code in (200, 201)
