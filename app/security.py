"""Owner-facing HTTP protection.

The app has public machine endpoints (cron, webhooks, bridge polling) plus a
private recruiter dashboard. This middleware protects the owner UI and normal
API surface when OWNER_PASSWORD is configured.
"""
import base64
import hmac

from fastapi import Request
from fastapi.responses import JSONResponse, Response
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import get_settings


_EXACT_PUBLIC_PATHS = {
    "/health",
    "/api/v1/cron/status",
    "/api/v1/cron/ai-selftest",
    "/api/v1/wa/poll",
    "/api/v1/wa/command",
    "/api/v1/wa/ack",
    "/api/v1/wa/inbound",
    "/api/v1/wa/status",
    "/api/v1/wa/qr",
    "/api/v1/wa/disconnect",
}

_PUBLIC_PREFIXES = (
    "/static/",
    "/api/v1/cron/",
    "/api/v1/webhook/whatsapp",
    "/api/v1/interviews/confirm/",
)


def owner_auth_is_configured() -> bool:
    settings = get_settings()
    return bool(settings.owner_auth_enabled and settings.owner_password)


def _is_public_path(path: str) -> bool:
    return path in _EXACT_PUBLIC_PATHS or any(path.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


def _unauthorized() -> Response:
    return JSONResponse(
        status_code=401,
        content={"detail": "Owner login required"},
        headers={"WWW-Authenticate": 'Basic realm="K Girdharlal HR"'},
    )


def _credentials_ok(auth_header: str) -> bool:
    if not auth_header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth_header.split(" ", 1)[1], validate=True).decode("utf-8")
    except Exception:
        return False
    username, sep, password = decoded.partition(":")
    if not sep:
        return False

    settings = get_settings()
    return (
        hmac.compare_digest(username, settings.owner_username)
        and hmac.compare_digest(password, settings.owner_password)
    )


class OwnerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS" or not owner_auth_is_configured():
            return await call_next(request)

        path = request.url.path
        if _is_public_path(path):
            return await call_next(request)

        if not _credentials_ok(request.headers.get("authorization", "")):
            return _unauthorized()

        return await call_next(request)
