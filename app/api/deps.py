"""Shared FastAPI dependencies."""
from typing import AsyncGenerator
from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.security import SessionUser

# Re-export so routes only import from deps
__all__ = ["get_db", "get_current_user", "require_role", "require_role_or_bridge"]


def get_current_user(request: Request) -> SessionUser:
    user = getattr(request.state, "user", None)
    if user:
        return user
    # Auth disabled (no OWNER_PASSWORD): preserve the historical open-access
    # behavior by treating every request as the admin owner.
    from app.security import owner_auth_is_configured
    if not owner_auth_is_configured():
        return SessionUser(username="owner", user_id=0, role="ADMIN", expires=0)
    raise HTTPException(status_code=401, detail="Not authenticated")


def require_role(*allowed_roles: str):
    def checker(user: SessionUser = Depends(get_current_user)) -> SessionUser:
        if user.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user
    return checker


def require_role_or_bridge(*allowed_roles: str):
    """Like require_role, but also lets the WhatsApp bridge through via X-Bridge-Key.

    For endpoints in security._BRIDGE_ALLOWED_PATHS the middleware admits bridge
    requests without a session; this dependency must not then reject them.
    """
    def checker(request: Request) -> SessionUser | None:
        from app.security import _bridge_credentials_ok
        if _bridge_credentials_ok(request):
            return None
        user = get_current_user(request)
        if user.role not in allowed_roles:
            raise HTTPException(status_code=403, detail="Insufficient permissions")
        return user
    return checker
