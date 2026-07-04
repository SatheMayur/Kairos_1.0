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
    return HTMLResponse(f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Sign in - K. Girdharlal HR</title>
  <link rel="icon" type="image/png" href="/static/kg-logo.png">
  <style>
    :root{{color-scheme:light;--ink:#1e2330;--muted:#6b7280;--border:#e2e5ec;--blue:#2563eb;--blue-dark:#1d4fd7;--danger:#be3c43;--gold:#f5d38b}}
    *{{box-sizing:border-box}}
    body{{margin:0;min-height:100vh;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;color:var(--ink);
      background:linear-gradient(115deg,#f6f1fb 0%,#efe6fa 38%,#e9defa 62%,#f3ecfd 100%)}}
    .shell{{height:100vh;display:grid;grid-template-columns:1.5fr 1fr;align-items:center;width:100%;max-width:1440px;margin:0 auto;
      padding:clamp(40px,5.5vh,56px) 48px;column-gap:clamp(32px,4vw,72px);overflow:hidden}}
    @media (max-width:1200px){{.shell{{padding-left:32px;padding-right:32px}}}}

    /* ── Left showcase panel ─────────────────────────────── */
    .showcase{{position:relative;height:100%;display:flex;flex-direction:column;align-items:center;padding:clamp(8px,2vh,24px) 8px 0;overflow:hidden}}
    .showcase-inner{{width:100%;max-width:880px;height:100%;display:flex;flex-direction:column}}
    .headline{{font-size:clamp(34px,2.9vw,50px);font-weight:800;letter-spacing:-1.3px;line-height:1.12;margin:0}}
    .headline .grad{{background:linear-gradient(90deg,#7c3aed 0%,#2563eb 55%,#db2777 100%);-webkit-background-clip:text;background-clip:text;color:transparent;margin-left:.08em}}
    .tagline{{margin:14px 0 0;font-size:clamp(15px,1.15vw,19px);color:#4b5563;font-weight:500}}
    .chips{{flex:1;position:relative;margin-top:20px;min-height:340px}}
    /* hero: bottom-anchored inside the container, floats free of the viewport edges */
    .hero{{position:absolute;left:50%;bottom:0;transform:translateX(-50%);width:clamp(620px,44vw,880px);z-index:1;pointer-events:none;
      animation:heroFloat 9s ease-in-out infinite}}
    @keyframes heroFloat{{0%,100%{{transform:translateX(-50%) translateY(0)}}50%{{transform:translateX(-50%) translateY(-4px)}}}}
    /* aura: extends the image's own bg color outward, then fades into the page —
       the image edge always sits on its own color, so no seam can ever show */
    .hero::before{{content:'';position:absolute;inset:-14% -18%;z-index:-1;
      background:radial-gradient(ellipse 58% 56% at 50% 46%,rgb(232,221,250) 55%,rgba(232,221,250,0) 82%);
      animation:auraPulse 12s ease-in-out infinite}}
    @keyframes auraPulse{{0%,100%{{opacity:1}}50%{{opacity:.82}}}}
    .hero img{{width:100%;height:auto;display:block;
      -webkit-mask-image:linear-gradient(90deg,transparent 0,#000 7%,#000 93%,transparent 100%),linear-gradient(180deg,transparent 0,#000 6%,#000 90%,transparent 100%);
      -webkit-mask-composite:source-in;
      mask-image:linear-gradient(90deg,transparent 0,#000 7%,#000 93%,transparent 100%),linear-gradient(180deg,transparent 0,#000 6%,#000 90%,transparent 100%);
      mask-composite:intersect}}
    .chip{{position:absolute;z-index:2;--rot:0deg;display:inline-flex;align-items:center;gap:11px;
      background:rgba(255,255,255,.62);-webkit-backdrop-filter:blur(18px) saturate(1.5);backdrop-filter:blur(18px) saturate(1.5);
      border:1px solid rgba(255,255,255,.85);border-radius:13px;
      padding:8px 14px;white-space:nowrap;
      box-shadow:0 14px 38px rgba(109,74,192,.15),inset 0 1px 0 rgba(255,255,255,.9);
      animation:float 7s ease-in-out infinite}}
    .chip .ico{{width:30px;height:30px;border-radius:8px;display:flex;align-items:center;justify-content:center;color:#fff;flex-shrink:0}}
    .chip .ct{{display:flex;flex-direction:column;line-height:1.2}}
    .chip .ct b{{font-size:13px;font-weight:700;color:#2f3542}}
    .chip .ct small{{font-size:10.5px;color:#8a8fa3;font-weight:500}}
    /* mockup layout: organic stagger, tiny random rotations for a hand-placed feel */
    .chip:nth-of-type(1){{top:4%;left:11%;--rot:-2deg;animation-delay:0s}}
    .chip:nth-of-type(2){{top:4%;right:12%;--rot:1.5deg;animation-delay:3s}}
    .chip:nth-of-type(3){{top:26%;left:0;--rot:1deg;animation-delay:1s}}
    .chip:nth-of-type(4){{top:28%;right:6%;--rot:-1.5deg;animation-delay:4s}}
    .chip:nth-of-type(5){{top:47%;left:3%;--rot:2deg;animation-delay:2s}}
    .chip:nth-of-type(6){{top:53%;right:0;--rot:-1deg;animation-delay:5s}}
    .chip:nth-of-type(7){{top:67%;left:0;--rot:1.5deg;animation-delay:2.5s}}
    @keyframes float{{0%,100%{{transform:translateY(0) rotate(var(--rot))}}50%{{transform:translateY(-6px) rotate(var(--rot))}}}}
    .blob{{position:absolute;border-radius:50%;filter:blur(70px);opacity:.5;pointer-events:none}}
    .blob.b1{{width:340px;height:340px;background:#d8c5f7;top:-60px;left:-80px}}
    .blob.b2{{width:280px;height:280px;background:#c9d8fb;bottom:-40px;right:0}}
    .blob.b3{{width:220px;height:220px;background:#f3c6e8;top:38%;right:-70px;opacity:.32}}
    .pt{{position:absolute;border-radius:50%;background:radial-gradient(circle,#fff 0%,rgba(255,255,255,0) 70%);pointer-events:none;animation:drift 9s ease-in-out infinite}}
    .pt.p1{{width:10px;height:10px;top:16%;left:10%;animation-delay:0s}}
    .pt.p2{{width:7px;height:7px;top:26%;right:14%;animation-delay:2s}}
    .pt.p3{{width:12px;height:12px;top:58%;left:6%;animation-delay:4s}}
    .pt.p4{{width:8px;height:8px;top:70%;right:9%;animation-delay:1s}}
    .pt.p5{{width:6px;height:6px;top:44%;left:16%;animation-delay:6s}}
    .pt.p6{{width:9px;height:9px;top:12%;right:24%;animation-delay:5s}}
    @keyframes drift{{0%,100%{{transform:translateY(0);opacity:.3}}50%{{transform:translateY(-14px);opacity:.65}}}}

    /* ── Right login card ────────────────────────────────── */
    .card-wrap{{display:flex;align-items:center;justify-content:center;padding:24px 0}}
    .card{{width:min(480px,100%);background:#fff;border-radius:24px;padding:clamp(30px,2.6vw,38px) clamp(32px,2.8vw,42px);box-shadow:0 30px 80px rgba(76,49,140,.16)}}
    .brand{{display:flex;align-items:center;gap:14px;margin-bottom:32px}}
    .mark{{width:54px;height:54px;border-radius:14px;background:linear-gradient(150deg,#eef7fc,#dbeff8);border:1.5px solid #cfe8f2;display:flex;align-items:center;justify-content:center;flex-shrink:0;box-shadow:0 4px 14px rgba(30,147,181,.18)}}
    .mark img{{width:34px;height:auto;display:block}}
    .brand-name{{font-size:22px;font-weight:800;letter-spacing:-.4px}}
    .brand-sub{{font-size:13px;color:var(--muted);margin-top:2px}}
    label{{display:block;margin:18px 0 8px;color:#374151;font-size:14px;font-weight:600}}
    .field{{position:relative}}
    input[type=text],input[type=password]{{width:100%;border:1.5px solid transparent;border-radius:11px;background:#f2f5fc;color:var(--ink);padding:15px 16px;font-size:15px;outline:none;transition:border-color .12s,box-shadow .12s,background .12s}}
    input:focus{{background:#fff;border-color:var(--blue);box-shadow:0 0 0 3.5px rgba(37,99,235,.13)}}
    .eye{{position:absolute;right:12px;top:50%;transform:translateY(-50%);cursor:pointer;color:#9ca3af;font-size:17px;user-select:none;background:none;border:0;padding:2px;width:auto;margin:0;box-shadow:none}}
    .eye:hover{{color:#4b5563}}
    .row{{display:flex;align-items:center;justify-content:space-between;margin-top:20px}}
    .remember{{display:flex;align-items:center;gap:9px;font-size:14.5px;color:#374151;cursor:pointer;font-weight:500}}
    .remember input{{width:17px;height:17px;accent-color:var(--blue);cursor:pointer}}
    .forgot{{font-size:14.5px;color:var(--blue);font-weight:700;text-decoration:none;cursor:pointer}}
    .forgot:hover{{text-decoration:underline}}
    .hint{{display:none;margin-top:10px;font-size:12.5px;color:#6b7280;background:#f3f4f6;border-radius:8px;padding:9px 12px;line-height:1.5}}
    .btn{{width:100%;margin-top:28px;border:0;border-radius:14px;background:var(--blue);color:#fff;font-weight:800;font-size:17px;padding:16px 14px;cursor:pointer;transition:background .12s;box-shadow:0 12px 30px rgba(37,99,235,.28)}}
    .btn:hover{{background:var(--blue-dark)}}
    .alert{{border:1px solid #efb7bc;background:#fde9ea;color:var(--danger);padding:10px 12px;border-radius:8px;font-size:13px;margin-bottom:14px}}
    .foot{{margin-top:22px;text-align:center;font-size:12px;color:#9ca3af}}

    @media (max-width:940px){{
      .shell{{grid-template-columns:1fr;padding:20px}}
      .showcase{{display:none}}
    }}
  </style>
</head>
<body>
  <div class="shell">
    <div class="showcase">
      <div class="blob b1"></div><div class="blob b2"></div><div class="blob b3"></div>
      <span class="pt p1"></span><span class="pt p2"></span><span class="pt p3"></span>
      <span class="pt p4"></span><span class="pt p5"></span><span class="pt p6"></span>
      <div class="showcase-inner">
      <h1 class="headline">K. Girdharlal <span class="grad">talent hub</span></h1>
      <p class="tagline">Sourcing se hiring tak — sab kuch ek hi jagah.</p>
      <div class="chips">
        <div class="hero"><img src="/static/login-hero-v2.jpg" alt=""></div>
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
          <label for="username">Email ID/Username</label>
          <div class="field">
            <input id="username" name="username" type="text" autocomplete="username" autofocus>
          </div>
          <label for="password">Password</label>
          <div class="field">
            <input id="password" name="password" type="password" autocomplete="current-password">
            <button type="button" class="eye" id="eye" onclick="togglePw()" aria-label="Show password">&#128065;</button>
          </div>
          <div class="row">
            <label class="remember"><input type="checkbox" name="remember" value="1"> Remember me</label>
            <a class="forgot" onclick="document.getElementById('forgot-hint').style.display='block';return false">Forgot password?</a>
          </div>
          <div class="hint" id="forgot-hint">Apne admin se contact karein — woh Users page se aapka password reset kar sakte hain.</div>
          <button type="submit" class="btn">Log in</button>
        </form>
        <div class="foot">K. Girdharlal International &middot; Recruitment dashboard</div>
      </main>
    </div>
  </div>
  <script>
    function togglePw(){{
      var p = document.getElementById('password');
      var e = document.getElementById('eye');
      if (p.type === 'password') {{ p.type = 'text'; e.innerHTML = '&#128584;'; }}
      else {{ p.type = 'password'; e.innerHTML = '&#128065;'; }}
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
        return _login_page(error="Invalid username or password.", next_url=next_url)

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

        if request.method == "OPTIONS" or not owner_auth_is_configured():
            return await call_next(request)

        path = request.url.path
        if _is_public_path(path):
            return await call_next(request)

        if path in _BRIDGE_ALLOWED_PATHS and _bridge_credentials_ok(request):
            return await call_next(request)

        session_user = _valid_session(request.cookies.get(SESSION_COOKIE, ""))
        if session_user is None:
            return _unauthorized(request)

        request.state.user = session_user
        return await call_next(request)
