"""Owner-facing HTTP protection with a normal login session.

Machine endpoints keep their own shared-secret checks. Owner UI and ordinary API
routes use an HttpOnly signed session cookie when OWNER_PASSWORD is configured.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import hmac
import html
import time
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware

from app.config import get_settings


@dataclasses.dataclass
class SessionUser:
    username: str
    user_id: int
    role: str
    expires: int


# ── Login throttling and live account state ──────────────────────────────────
# In-process state: enough for the single-server deployment. A multi-worker
# deployment would need this in the database or a shared cache.
LOGIN_MAX_FAILURES = 5
LOGIN_LOCK_SECONDS = 15 * 60
USER_STATE_CACHE_SECONDS = 30

_login_failures: dict[str, list[float]] = {}
_user_state_cache: dict[int, tuple[float, Optional[tuple[bool, str]]]] = {}


def reset_auth_state() -> None:
    """Forget login failures and cached account state (tests, admin changes)."""
    _login_failures.clear()
    _user_state_cache.clear()


def invalidate_user_state(user_id: int) -> None:
    """Call after changing a user's role or active flag so it applies at once."""
    _user_state_cache.pop(int(user_id), None)


def _login_key(username: str) -> str:
    return (username or "").strip().casefold()


def _login_locked(username: str, now: float | None = None) -> bool:
    now = now or time.time()
    recent = [t for t in _login_failures.get(_login_key(username), []) if now - t < LOGIN_LOCK_SECONDS]
    _login_failures[_login_key(username)] = recent
    return len(recent) >= LOGIN_MAX_FAILURES


def _record_login_failure(username: str) -> None:
    _login_failures.setdefault(_login_key(username), []).append(time.time())


async def _live_user_state(user_id: int) -> Optional[tuple[bool, str]]:
    """(is_active, role) from the users table, or None when there is no such row.

    The cookie only proves who logged in; whether that account is still active,
    and with which role, must come from the database on (almost) every request.
    """
    cached = _user_state_cache.get(user_id)
    if cached and time.time() - cached[0] < USER_STATE_CACHE_SECONDS:
        return cached[1]
    from app.database import AsyncSessionLocal
    from app.models.user import User
    try:
        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(User.is_active, User.role).where(User.id == user_id)
            )).first()
    except Exception:
        return None  # users table not reachable: fall back to the signed cookie
    state = (bool(row[0]), str(getattr(row[1], "value", row[1]))) if row else None
    _user_state_cache[user_id] = (time.time(), state)
    return state


SESSION_COOKIE = "kg_owner_session"
SESSION_TTL_SECONDS = 12 * 60 * 60
REMEMBER_TTL_SECONDS = 30 * 24 * 60 * 60  # "Remember me" keeps the session for 30 days

_EXACT_PUBLIC_PATHS = {
    "/",
    "/health",
    "/favicon.ico",
    "/login",
    "/logout",
    "/api/v1/cron/status",
    "/api/v1/cron/ai-selftest",
    "/api/v1/wa/poll",
    "/api/v1/wa/command",
    "/api/v1/wa/ack",
    "/api/v1/wa/receipt",
    "/api/v1/wa/inbound",
    "/api/v1/wa/status",
    "/api/v1/wa/qr",
    "/api/v1/wa/disconnect",
    "/api/v1/import/apna-token-extension",
}

_PUBLIC_PREFIXES = (
    "/static/",
    "/api/v1/cron/",
    "/api/v1/webhook/whatsapp",
    "/api/v1/interviews/confirm/",
)

# Paths that fall UNDER a public prefix but must still require a logged-in session.
# The WhatsApp inbound webhook has to be public (WAHA posts to it with no cookie),
# but the debug send endpoint under the same prefix would otherwise let anyone on
# the network send a WhatsApp from the company number. It is only ever called from
# the authenticated System page, so requiring auth here breaks nothing legitimate.
_FORCE_AUTH_PATHS = {
    "/api/v1/webhook/whatsapp/test",
}

# Prefixes that fall under a public prefix but must require a logged-in session.
# Candidate resumes are stored under the public /static mount, so their (sha256)
# URLs were downloadable by anyone who had the link — real PII with no auth. The
# rest of /static (logo, css, js, login hero) stays public so the login page still
# renders before sign-in; only the resumes folder now needs a session. The
# authenticated UI sends the session cookie, so in-app viewing is unaffected.
_FORCE_AUTH_PREFIXES = (
    "/static/resumes/",
)

_BRIDGE_ALLOWED_PATHS = {
    "/api/v1/memory/sync",
    "/api/v1/resumes/ingest",
}

router = APIRouter(include_in_schema=False)


def owner_auth_is_configured() -> bool:
    settings = get_settings()
    return bool(settings.owner_auth_enabled and settings.owner_password)


def _signing_secret() -> bytes:
    settings = get_settings()
    secret = settings.secret_key or settings.owner_password or settings.bridge_api_secret
    return secret.encode("utf-8")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def create_session_value(
    username: str | None = None,
    user_id: int = 0,
    role: str = "ADMIN",
    now: int | None = None,
    ttl: int | None = None,
) -> str:
    settings = get_settings()
    issued = int(now or time.time())
    expires = issued + (ttl or SESSION_TTL_SECONDS)
    user = username or settings.owner_username
    role = getattr(role, "value", role)  # accept UserRole enum or plain string
    payload = f"{user}|{user_id}|{role}|{expires}"
    sig = hmac.new(_signing_secret(), payload.encode("utf-8"), hashlib.sha256).digest()
    return f"{_b64(payload.encode('utf-8'))}.{_b64(sig)}"


def _valid_session(cookie_value: str) -> Optional[SessionUser]:
    try:
        payload_b64, sig_b64 = cookie_value.split(".", 1)
        payload = _unb64(payload_b64).decode("utf-8")
        expected = hmac.new(_signing_secret(), payload.encode("utf-8"), hashlib.sha256).digest()
        actual = _unb64(sig_b64)
        if not hmac.compare_digest(actual, expected):
            return None
        parts = payload.split("|")
        if len(parts) == 4:
            username, user_id_s, role, expires_s = parts
        elif len(parts) == 2:
            username, expires_s = parts
            user_id_s, role = "0", "ADMIN"
        else:
            return None
        if int(expires_s) <= int(time.time()):
            return None
        return SessionUser(username=username, user_id=int(user_id_s), role=role, expires=int(expires_s))
    except Exception:
        return None


def _is_public_path(path: str) -> bool:
    if path in _FORCE_AUTH_PATHS or any(path.startswith(p) for p in _FORCE_AUTH_PREFIXES):
        return False
    return path in _EXACT_PUBLIC_PATHS or any(path.startswith(prefix) for prefix in _PUBLIC_PREFIXES)


def _bridge_credentials_ok(request: Request) -> bool:
    settings = get_settings()
    bridge_key = request.headers.get("x-bridge-key", "")
    return bool(settings.bridge_api_secret and hmac.compare_digest(bridge_key, settings.bridge_api_secret))


def _wants_html(request: Request) -> bool:
    accept = request.headers.get("accept", "")
    return request.url.path.startswith("/ui") or "text/html" in accept


def _login_url(request: Request) -> str:
    next_path = request.url.path
    if request.url.query:
        next_path += f"?{request.url.query}"
    return f"/login?next={quote(next_path)}"


def _unauthorized(request: Request) -> Response:
    if _wants_html(request):
        return RedirectResponse(_login_url(request), status_code=303)
    return JSONResponse(status_code=401, content={"detail": "Owner login required"})


def _login_page(*, error: str = "", next_url: str = "/ui/") -> HTMLResponse:
    safe_error = html.escape(error)
    safe_next = html.escape(next_url or "/ui/", quote=True)
    error_html = f'<div class="alert">{safe_error}</div>' if safe_error else ""
    # no-store: without it browsers heuristically cache this page and keep
    # showing a STALE design after every redeploy (bit us 2026-07-09).
    return HTMLResponse(headers={"Cache-Control": "no-store, must-revalidate"}, content=f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sign in - K. Girdharlal HR</title>
  <link rel="icon" type="image/png" href="/static/kg-logo.png">
  <style>
    :root{{color-scheme:light;--ink:#161b28;--muted:#6b7280;--border:#e2e5ec;--blue:#2563eb;--blue-dark:#1d4fd7;--danger:#be3c43}}
    *{{box-sizing:border-box}}
    body{{margin:0;min-height:100vh;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;color:var(--ink);
      background:linear-gradient(115deg,#f7f3fc 0%,#efe7fb 40%,#e7ddfa 65%,#f2ebfd 100%);overflow-x:hidden}}

    /* ── Top header bar ──────────────────────────────────── */
    .top{{position:fixed;top:0;left:0;right:0;z-index:20;max-width:1460px;margin:0 auto;
      display:flex;align-items:center;justify-content:space-between;padding:14px clamp(20px,2.6vw,40px)}}
    .top-brand{{display:flex;align-items:center;gap:12px}}
    .top-brand img{{width:44px;height:auto}}
    .tb-name{{font-size:19px;font-weight:800;letter-spacing:-.3px;line-height:1.15}}
    .tb-sub{{font-size:12px;color:var(--muted);font-weight:500}}
    .help{{display:flex;align-items:center;gap:11px;text-decoration:none}}
    .help .hp-ic{{width:40px;height:40px;border-radius:50%;background:#fff;display:flex;align-items:center;justify-content:center;
      color:#4b5563;box-shadow:0 6px 18px rgba(109,74,192,.14)}}
    .help b{{display:block;font-size:13.5px;color:#3f4655;font-weight:700}}
    .help small{{font-size:12.5px;color:var(--blue);font-weight:700}}
    .help:hover small{{text-decoration:underline}}

    /* 1460px container, 58/42 split — keeps the card pulled in toward the hero
       instead of drifting to the screen edge on wide monitors. overflow:hidden:
       the decorative aura/blob boxes extend past the viewport and would otherwise
       add phantom scroll height; the shell is min 100vh and grows with content,
       so real content is never cut — only off-page decoration. */
    .shell{{min-height:100vh;display:grid;grid-template-columns:1.4fr 1fr;align-items:center;width:100%;max-width:1460px;margin:0 auto;
      padding:clamp(68px,9vh,88px) clamp(20px,2.6vw,40px) clamp(36px,5vh,50px);column-gap:clamp(20px,2.6vw,48px);overflow:hidden}}

    /* ── Left showcase panel ─────────────────────────────── */
    .showcase{{position:relative;height:100%;display:flex;flex-direction:column;padding:clamp(4px,1.5vh,18px) 8px 0}}
    /* decoration layer: clips the blurred blobs' ink overflow, which otherwise
       adds phantom page height (a needless scrollbar) past the viewport */
    .decor{{position:absolute;inset:0;overflow:hidden;pointer-events:none}}
    /* Text zone ALWAYS paints above the hero/aura: on short screens the photo can
       rise this high, and it must never clip the headline (seen 2026-07-09). */
    .headline,.tagline,.tag-bar{{position:relative;z-index:6}}
    .headline{{font-size:clamp(36px,3.2vw,56px);font-weight:800;letter-spacing:-1.6px;line-height:1.08;margin:0}}
    .headline .grad{{background:linear-gradient(90deg,#7c3aed 0%,#2563eb 55%,#db2777 100%);-webkit-background-clip:text;background-clip:text;color:transparent}}
    .tagline{{margin:16px 0 0;font-size:clamp(15px,1.2vw,19px);color:#4b5563;font-weight:500}}
    .tag-bar{{width:88px;height:4px;border-radius:99px;background:linear-gradient(90deg,#7c3aed,#d9c1fa);margin-top:16px}}
    .stage{{flex:1;position:relative;margin-top:12px;min-height:340px}}
    /* orderly two-column feature grid (left), hero photo (center-right behind).
       Resized and aligned for visual balance (220x58). */
    .grid-chips{{position:absolute;left:-15px;bottom:4%;z-index:7;display:grid;grid-template-columns:repeat(2,220px);
      row-gap:14px;column-gap:16px}}
    .chip{{display:flex;align-items:center;gap:10px;width:100%;height:58px;min-width:0;background:#fff;
      border:1px solid #f1edfa;border-radius:12px;padding:0 12px;white-space:nowrap;overflow:hidden;
      box-shadow:0 4px 12px rgba(76,49,140,.08);transition:transform .2s ease,box-shadow .2s ease}}
    .chip:hover{{transform:translateY(-2px);box-shadow:0 8px 20px rgba(76,49,140,.14)}}
    .chip .ico{{width:38px;height:38px;border-radius:10px;display:flex;align-items:center;justify-content:center;color:#fff;flex-shrink:0}}
    .chip .ct{{display:flex;flex-direction:column;justify-content:center;line-height:1.25;min-width:0}}
    .chip .ct b{{font-size:12px;font-weight:700;color:#2f3542;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    .chip .ct small{{font-size:10px;color:#8a8fa3;font-weight:500;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
    /* smaller laptops: slightly narrower cards so the grid claims less of the photo */
    @media (max-width:1440px){{
      .grid-chips{{grid-template-columns:repeat(2,200px);row-gap:12px;column-gap:14px;left:-10px}}
      .chip{{height:56px;padding:0 10px}}
      .chip .ico{{width:36px;height:36px}}
      .chip .ct b{{font-size:11.5px}}
      .chip .ct small{{font-size:9.5px}}
      .hero img{{margin-left:20%}}
    }}
    /* tablets: 1-column grid so chips stack on the left and never cover the face or laptop */
    @media (max-width:1200px){{
      .grid-chips{{grid-template-columns:210px;row-gap:10px;left:0}}
      .chip{{height:54px}}
      .hero img{{margin-left:10%}}
    }}
    /* Hero is sized by VIEWPORT HEIGHT (not width) so it can never grow tall
       enough to reach the headline; anchored to the stage bottom. */
    /* Centered in the stage (slight right bias toward the card, like the target),
       sized by viewport height so it fills the middle without reaching the text. */
    .hero{{position:absolute;left:0;right:0;bottom:0;display:flex;justify-content:center;z-index:2;pointer-events:none;
      animation:heroFloat 9s ease-in-out infinite}}
    @keyframes heroFloat{{0%,100%{{transform:translateY(0)}}50%{{transform:translateY(-4px)}}}}
    .hero-in{{position:relative;display:block}}
    /* NO aura layer: any flat halo color eventually mismatches the page gradient
       and reads as a grey slab. The wide mask fades below do all the blending —
       the photo's own background dissolves into the page over ~100px. */
    .hero img{{height:clamp(350px,62vh,600px);width:auto;max-width:100%;margin-left:24%;object-fit:contain;object-position:bottom;display:block;
      -webkit-mask-image:linear-gradient(90deg,transparent 0,#000 18%,#000 82%,transparent 100%),linear-gradient(180deg,transparent 0,#000 16%,#000 88%,transparent 100%);
      -webkit-mask-composite:source-in;
      mask-image:linear-gradient(90deg,transparent 0,#000 18%,#000 82%,transparent 100%),linear-gradient(180deg,transparent 0,#000 16%,#000 88%,transparent 100%);
      mask-composite:intersect}}
    /* floating decorative bubbles (people / doc / paper-plane), as in the mockup */
    .bub{{position:absolute;border-radius:50%;display:flex;align-items:center;justify-content:center;z-index:4;pointer-events:none;
      box-shadow:0 12px 30px rgba(109,74,192,.16);animation:float 7s ease-in-out infinite}}
    .bub.people{{width:62px;height:62px;background:#ece2fb;top:2%;left:52%;color:#7c3aed;animation-delay:1s}}
    .bub.doc{{width:58px;height:58px;background:#fbe4f1;top:38%;right:0;color:#db2777;animation-delay:3s}}
    .plane{{position:absolute;top:5%;right:10%;z-index:4;color:#0ea5b7;transform:rotate(-12deg);pointer-events:none;animation:float 8s ease-in-out infinite;animation-delay:2s}}
    @keyframes float{{0%,100%{{transform:translateY(0)}}50%{{transform:translateY(-7px)}}}}
    .blob{{position:absolute;border-radius:50%;filter:blur(70px);opacity:.5;pointer-events:none}}
    .blob.b1{{width:340px;height:340px;background:#d8c5f7;top:-60px;left:-80px}}
    .blob.b2{{width:280px;height:280px;background:#c9d8fb;bottom:0;right:0}}
    .blob.b3{{width:220px;height:220px;background:#f3c6e8;top:38%;right:-70px;opacity:.32}}
    .pt{{position:absolute;border-radius:50%;background:radial-gradient(circle,#fff 0%,rgba(255,255,255,0) 70%);pointer-events:none;animation:drift 9s ease-in-out infinite}}
    .pt.p1{{width:10px;height:10px;top:16%;left:10%;animation-delay:0s}}
    .pt.p2{{width:7px;height:7px;top:26%;right:14%;animation-delay:2s}}
    .pt.p3{{width:12px;height:12px;top:58%;left:6%;animation-delay:4s}}
    .pt.p4{{width:8px;height:8px;top:70%;right:9%;animation-delay:1s}}
    .pt.p5{{width:6px;height:6px;top:44%;left:16%;animation-delay:6s}}
    .pt.p6{{width:9px;height:9px;top:12%;right:24%;animation-delay:5s}}
    @keyframes drift{{0%,100%{{transform:translateY(0);opacity:.3}}50%{{transform:translateY(-14px);opacity:.65}}}}
    .foot-page{{position:fixed;bottom:10px;left:0;right:0;text-align:center;font-size:12.5px;color:#8a8fa3;z-index:5;pointer-events:none}}

    /* ── Right login card ────────────────────────────────── */
    /* z-index above the showcase: the positioned hero/aura must NEVER be able to
       paint over the login form, whatever size the photo ends up at. */
    .card-wrap{{position:relative;z-index:10;display:flex;align-items:center;justify-content:center;padding:12px 0}}
    .card{{width:min(500px,100%);background:#fff;border-radius:26px;padding:clamp(26px,2.4vw,36px) clamp(28px,2.6vw,40px);box-shadow:0 30px 80px rgba(76,49,140,.16)}}
    .brand{{display:flex;align-items:center;justify-content:center;gap:14px;margin-bottom:26px}}
    .mark{{width:56px;height:56px;border-radius:14px;background:linear-gradient(150deg,#eef7fc,#dbeff8);border:1.5px solid #cfe8f2;display:flex;align-items:center;justify-content:center;flex-shrink:0;box-shadow:0 4px 14px rgba(30,147,181,.18)}}
    .mark img{{width:36px;height:auto;display:block}}
    .brand-name{{font-size:23px;font-weight:800;letter-spacing:-.4px}}
    .brand-sub{{font-size:13px;color:var(--muted);margin-top:2px}}
    label{{display:block;margin:16px 0 8px;color:#374151;font-size:14px;font-weight:700}}
    .field{{position:relative}}
    .fi{{position:absolute;left:14px;top:50%;transform:translateY(-50%);color:#9aa1b2;display:flex;pointer-events:none}}
    input[type=text],input[type=password]{{width:100%;border:1.5px solid #e4e7ef;border-radius:12px;background:#fff;color:var(--ink);padding:14px 16px 14px 44px;font-size:15px;outline:none;transition:border-color .12s,box-shadow .12s}}
    input:focus{{border-color:var(--blue);box-shadow:0 0 0 3.5px rgba(37,99,235,.13)}}
    .eye{{position:absolute;right:12px;top:50%;transform:translateY(-50%);cursor:pointer;color:#9ca3af;font-size:17px;user-select:none;background:none;border:0;padding:2px;width:auto;margin:0;box-shadow:none}}
    .eye:hover{{color:#4b5563}}
    .row{{display:flex;align-items:center;justify-content:space-between;margin-top:18px}}
    .remember{{display:flex;align-items:center;gap:9px;font-size:14.5px;color:#374151;cursor:pointer;font-weight:500;margin:0}}
    .remember input{{width:17px;height:17px;accent-color:var(--blue);cursor:pointer;padding:0}}
    .forgot{{font-size:14.5px;color:var(--blue);font-weight:700;text-decoration:none;cursor:pointer}}
    .forgot:hover{{text-decoration:underline}}
    .hint{{display:none;margin-top:10px;font-size:12.5px;color:#6b7280;background:#f3f4f6;border-radius:8px;padding:9px 12px;line-height:1.5}}
    .btn{{position:relative;width:100%;margin-top:24px;border:0;border-radius:999px;background:var(--blue);color:#fff;font-weight:800;font-size:17px;padding:15px 14px;cursor:pointer;transition:background .12s;box-shadow:0 12px 30px rgba(37,99,235,.28)}}
    .btn:hover{{background:var(--blue-dark)}}
    .btn .arr{{position:absolute;right:20px;top:50%;transform:translateY(-50%);font-weight:800}}
    .or{{display:flex;align-items:center;gap:12px;margin:22px 0 14px;color:#9aa1b2;font-size:11.5px;font-weight:700;letter-spacing:.09em}}
    .or::before,.or::after{{content:'';flex:1;height:1px;background:#e7eaf1}}
    .sso{{display:grid;grid-template-columns:1fr 1fr;gap:12px}}
    .sso button{{display:flex;align-items:center;justify-content:center;gap:9px;background:#fff;border:1.5px solid #e4e7ef;border-radius:12px;
      padding:12px 10px;font-size:14.5px;font-weight:700;color:#374151;cursor:pointer;transition:border-color .12s,box-shadow .12s}}
    .sso button:hover{{border-color:#c9cfdd;box-shadow:0 4px 14px rgba(60,66,87,.08)}}
    .secure{{margin-top:18px;display:flex;gap:8px;align-items:center;justify-content:center;font-size:12.5px;color:#6b7280}}
    .alert{{border:1px solid #efb7bc;background:#fde9ea;color:var(--danger);padding:10px 12px;border-radius:8px;font-size:13px;margin-bottom:14px}}

    /* Short windows (debug bars, small laptops): tighten paddings so the card
       fits without cutting; if it truly can't fit, the page scrolls (never clips). */
    @media (max-height:720px){{
      .shell{{padding-top:62px;padding-bottom:20px}}
      .card{{padding:20px 28px}}
      .brand{{margin-bottom:16px}}
      .btn{{margin-top:18px;padding:13px 14px}}
      .or{{margin:16px 0 12px}}
      .secure{{margin-top:12px}}
      .foot-page{{display:none}}
    }}
    @media (max-width:940px){{
      .shell{{grid-template-columns:1fr;padding:84px 16px 56px}}
      .showcase{{display:none}}
      .help b{{display:none}}
      .top-brand img{{width:34px}}
      .tb-name{{font-size:15.5px;white-space:nowrap}}
      .tb-sub{{display:none}}
    }}
  </style>
</head>
<body>
  <header class="top">
    <div class="top-brand">
      <img src="/static/kg-logo.png" alt="K. Girdharlal logo">
      <div>
        <div class="tb-name">K. Girdharlal HR</div>
        <div class="tb-sub">AI Recruitment Operations</div>
      </div>
    </div>
    <a class="help" href="mailto:hr@kgirdharlal.com">
      <span class="hp-ic"><svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 12a9 9 0 0 1 18 0"/><path d="M3 12v4a2 2 0 0 0 2 2h1v-6H5a2 2 0 0 0-2 2z" fill="currentColor" stroke="none"/><path d="M21 12v4a2 2 0 0 1-2 2h-1v-6h1a2 2 0 0 1 2 2z" fill="currentColor" stroke="none"/></svg></span>
      <span><b>Need Help?</b><small>hr@kgirdharlal.com</small></span>
    </a>
  </header>
  <div class="shell">
    <div class="showcase">
      <div class="decor">
        <div class="blob b1"></div><div class="blob b2"></div><div class="blob b3"></div>
        <span class="pt p1"></span><span class="pt p2"></span><span class="pt p3"></span>
        <span class="pt p4"></span><span class="pt p5"></span><span class="pt p6"></span>
      </div>
      <h1 class="headline">K. Girdharlal<br><span class="grad">talent hub</span></h1>
      <p class="tagline">Sourcing se hiring tak — sab kuch ek hi jagah.</p>
      <div class="tag-bar"></div>
      <div class="stage">
        <div class="hero"><span class="hero-in"><img src="/static/login-hero-v2.jpg" alt=""></span></div>
        <span class="bub people"><svg width="26" height="26" viewBox="0 0 24 24" fill="currentColor"><path d="M9 11a4 4 0 1 0 0-8 4 4 0 0 0 0 8zm0 2c-3.3 0-7 1.7-7 4v2h14v-2c0-2.3-3.7-4-7-4zm8-2.2a3.4 3.4 0 1 0-2.3-6 5.9 5.9 0 0 1 0 5.9c.7.1 1.5.1 2.3.1zM18 13.2c1.9.8 4 2 4 3.8v2h-4v-2c0-1.5-.8-2.8-2-3.8h2z"/></svg></span>
        <span class="bub doc"><svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M12 18v-6"/><path d="M9 15l3 3 3-3"/></svg></span>
        <span class="plane"><svg width="34" height="34" viewBox="0 0 24 24" fill="currentColor"><path d="M2 21l21-9L2 3v7l15 2-15 2z"/></svg></span>
        <div class="grid-chips">
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#8b5cf6,#6d28d9)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.9 4.6L18.5 9.5l-4.6 1.9L12 16l-1.9-4.6L5.5 9.5l4.6-1.9z" fill="white" stroke="none"/><path d="M19 15l.8 1.9 1.9.8-1.9.8L19 20.4l-.8-1.9-1.9-.8 1.9-.8z" fill="white" stroke="none"/></svg></span><span class="ct"><b>AI Screening</b><small>Smart AI screening</small></span></span>
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#22c55e,#15803d)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5c-1.6 0-3.1-.4-4.4-1.2L3 20l1.2-5.1A8.5 8.5 0 1 1 21 11.5z"/></svg></span><span class="ct"><b>WhatsApp Outreach</b><small>Automated outreach</small></span></span>
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#3b82f6,#1d4ed8)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><path d="M14 2v6h6"/><path d="M16 13H8"/><path d="M16 17H8"/></svg></span><span class="ct"><b>Resume Bank</b><small>Organized resumes</small></span></span>
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#ec4899,#be185d)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.4" stroke-linecap="round"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.35-4.35"/></svg></span><span class="ct"><b>Smart Sourcing</b><small>Find best candidates</small></span></span>
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#f59e0b,#d97706)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="17" rx="2"/><path d="M16 2v4M8 2v4M3 10h18"/></svg></span><span class="ct"><b>Interviews</b><small>Schedule interviews</small></span></span>
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#06b6d4,#0e7490)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.4" stroke-linecap="round"><path d="M6 20v-5"/><path d="M12 20V9"/><path d="M18 20V4"/></svg></span><span class="ct"><b>Analytics</b><small>Data driven insights</small></span></span>
        <span class="chip"><span class="ico" style="background:linear-gradient(135deg,#14b8a6,#0f766e)"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18"/><path d="M15 3v12"/></svg></span><span class="ct"><b>Pipeline Kanban</b><small>Track hiring pipeline</small></span></span>
        </div>
      </div>
    </div>

    <div class="card-wrap">
      <main class="card">
        <div class="brand">
          <div class="mark"><img src="/static/kg-logo.png" alt="K. Girdharlal logo"></div>
          <div>
            <div class="brand-name">K. Girdharlal HR</div>
            <div class="brand-sub">AI recruitment operations</div>
          </div>
        </div>
        {error_html}
        <form method="post" action="/login">
          <input type="hidden" name="next_url" value="{safe_next}">
          <label for="username">Email ID / Username</label>
          <div class="field">
            <span class="fi"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 6L2 7"/></svg></span>
            <input id="username" name="username" type="text" autocomplete="username" placeholder="Enter email or username" autofocus>
          </div>
          <label for="password">Password</label>
          <div class="field">
            <span class="fi"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg></span>
            <input id="password" name="password" type="password" autocomplete="current-password" placeholder="Enter password" style="padding-right:44px">
            <button type="button" class="eye" id="eye" onclick="togglePw()" aria-label="Show password">&#128065;</button>
          </div>
          <div class="row">
            <label class="remember"><input type="checkbox" name="remember" value="1" checked> Remember me</label>
            <a class="forgot" onclick="document.getElementById('forgot-hint').style.display='block';return false">Forgot password?</a>
          </div>
          <div class="hint" id="forgot-hint">Apne admin se contact karein — woh Users page se aapka password reset kar sakte hain.</div>
          <button type="submit" class="btn">Log in <span class="arr">&#8594;</span></button>
        </form>
        <div class="or">OR CONTINUE WITH</div>
        <div class="sso">
          <button type="button" onclick="ssoHint()"><svg width="18" height="18" viewBox="0 0 48 48"><path fill="#EA4335" d="M24 9.5c3.5 0 6.6 1.2 9.1 3.6l6.8-6.8C35.8 2.4 30.3 0 24 0 14.6 0 6.5 5.4 2.6 13.2l7.9 6.2C12.4 13.4 17.7 9.5 24 9.5z"/><path fill="#4285F4" d="M46.5 24.5c0-1.6-.1-3.1-.4-4.5H24v9h12.7c-.6 3-2.3 5.5-4.8 7.2l7.7 6c4.5-4.2 6.9-10.4 6.9-17.7z"/><path fill="#FBBC05" d="M10.5 28.6c-.5-1.5-.8-3-.8-4.6s.3-3.1.8-4.6l-7.9-6.2C.9 16.5 0 20.1 0 24s.9 7.5 2.6 10.8l7.9-6.2z"/><path fill="#34A853" d="M24 48c6.3 0 11.6-2.1 15.6-5.8l-7.7-6c-2.1 1.4-4.8 2.3-7.9 2.3-6.3 0-11.6-3.9-13.5-9.4l-7.9 6.2C6.5 42.6 14.6 48 24 48z"/></svg> Google</button>
          <button type="button" onclick="ssoHint()"><svg width="17" height="17" viewBox="0 0 23 23"><rect x="1" y="1" width="10" height="10" fill="#F35325"/><rect x="12" y="1" width="10" height="10" fill="#81BC06"/><rect x="1" y="12" width="10" height="10" fill="#05A6F0"/><rect x="12" y="12" width="10" height="10" fill="#FFBA08"/></svg> Microsoft</button>
        </div>
        <div class="hint" id="sso-hint">Google / Microsoft login jald aa raha hai — abhi ke liye email/password se login karein.</div>
        <div class="secure"><svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-3.6 8-10V5l-8-3-8 3v7c0 6.4 8 10 8 10z"/><path d="m9 12 2 2 4-4"/></svg> Secure login protected by industry standard encryption</div>
      </main>
    </div>
  </div>
  <div class="foot-page">&copy; 2026 K. Girdharlal International &middot; All rights reserved</div>
  <script>
    function togglePw(){{
      var p = document.getElementById('password');
      var e = document.getElementById('eye');
      if (p.type === 'password') {{ p.type = 'text'; e.innerHTML = '&#128584;'; }}
      else {{ p.type = 'password'; e.innerHTML = '&#128065;'; }}
    }}
    function ssoHint(){{
      document.getElementById('sso-hint').style.display = 'block';
    }}
  </script>
</body>
</html>""")


@router.get("/login", response_class=HTMLResponse)
async def login_page(next: str = "/ui/"):
    if not owner_auth_is_configured():
        return RedirectResponse(next or "/ui/", status_code=303)
    return _login_page(next_url=next)


@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(""),
    password: str = Form(""),
    next_url: str = Form("/ui/"),
    remember: str = Form(""),
):
    if not owner_auth_is_configured():
        return _login_page(error="Authentication not configured.", next_url=next_url)

    from app.database import AsyncSessionLocal
    from app.models.user import User
    from app.services.password import verify_password, hash_password

    username = (username or "").strip()
    authenticated_user: Optional[User] = None

    if _login_locked(username):
        locked = _login_page(error="Too many failed attempts. Please try again in 15 minutes.",
                             next_url=next_url)
        locked.status_code = 429
        return locked

    async with AsyncSessionLocal() as db:
        result = await db.execute(select(User).where(User.username == username, User.is_active == True))
        db_user = result.scalars().first()

        if db_user and verify_password(password or "", db_user.password_hash):
            authenticated_user = db_user
            db_user.last_login_at = __import__("datetime").datetime.utcnow()
            await db.commit()
        elif not db_user:
            # Fallback: if no users exist in DB and env-var credentials match,
            # auto-create the bootstrap Admin user.
            settings = get_settings()
            user_count = await db.scalar(select(func.count()).select_from(User))
            if (
                user_count == 0
                and hmac.compare_digest(username, settings.owner_username)
                and hmac.compare_digest(password or "", settings.owner_password)
            ):
                new_admin = User(
                    username=settings.owner_username,
                    display_name=settings.owner_username.title(),
                    password_hash=hash_password(settings.owner_password),
                    role="ADMIN",
                    is_active=True,
                )
                db.add(new_admin)
                await db.commit()
                await db.refresh(new_admin)
                authenticated_user = new_admin

    if not authenticated_user:
        _record_login_failure(username)
        return _login_page(error="Invalid username or password.", next_url=next_url)

    _login_failures.pop(_login_key(username), None)
    invalidate_user_state(authenticated_user.id)
    target = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/ui/"
    ttl = REMEMBER_TTL_SECONDS if remember else SESSION_TTL_SECONDS
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        create_session_value(
            authenticated_user.username,
            user_id=authenticated_user.id,
            # .value, not str(): for a (str, Enum) mixin an f-string renders
            # "UserRole.ADMIN", which would fail every role check.
            role=getattr(authenticated_user.role, "value", authenticated_user.role),
            ttl=ttl,
        ),
        max_age=ttl,
        httponly=True,
        secure=request.url.scheme == "https",
        samesite="lax",
        path="/",
    )
    return response


@router.get("/logout")
async def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


class OwnerAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        request.state.user = None

        if request.method == "OPTIONS":
            return await call_next(request)

        path = request.url.path
        if not owner_auth_is_configured():
            # Development may run without a password. Production must never
            # serve candidate data to everyone because a setting is missing.
            if get_settings().app_env.lower() == "production" and not _is_public_path(path):
                return JSONResponse(status_code=503, content={
                    "detail": "Login is not configured. Set OWNER_PASSWORD and restart."})
            return await call_next(request)

        if _is_public_path(path):
            return await call_next(request)

        if path in _BRIDGE_ALLOWED_PATHS and _bridge_credentials_ok(request):
            return await call_next(request)

        session_user = _valid_session(request.cookies.get(SESSION_COOKIE, ""))
        if session_user is None:
            return _unauthorized(request)

        # A deactivated account loses access now, not when its cookie expires,
        # and the role always comes from the database, not from an old cookie.
        if session_user.user_id:
            state = await _live_user_state(session_user.user_id)
            if state is not None:
                is_active, role = state
                if not is_active:
                    return _unauthorized(request)
                session_user = dataclasses.replace(session_user, role=role)

        request.state.user = session_user
        return await call_next(request)
