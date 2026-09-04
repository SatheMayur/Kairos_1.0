"""Keep the Apna login token fresh automatically.

Apna's employer JWT lives in the browser's localStorage and expires every ~7
days. This launches a PERSISTENT Chromium profile (.apna_login_profile) that
stays logged into Apna, reads the current __token__, and hands it to the local
Kairos app via the same endpoint the Chrome extension uses.

Two modes:
  python apna_token_refresh.py            # headless — silent refresh (scheduled every 12h)
  python apna_token_refresh.py --login    # visible window — one-time OTP login to seed the profile

Once the profile is logged in, the headless mode renews the JWT with zero human
interaction for as long as Apna keeps the underlying session alive (weeks).

Prints exactly one machine-readable line to stdout:
  RESULT {"ok": true, "expires_at": 1788...}
  RESULT {"ok": false, "needs_login": true, "reason": "no_valid_token_in_profile"}
"""
import argparse
import asyncio
import base64
import json
import re
import sys
import time
import urllib.request
from pathlib import Path

BASE = Path(__file__).parent
PROFILE = BASE / ".apna_login_profile"
KEYFILE = BASE / ".apna_connector_key"
DB = BASE / "recruitment.db"
KAIROS_URL = "http://127.0.0.1:8000/api/v1/import/apna-token-extension"
TOKEN_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")

READ_TOKEN_JS = """() => {
  const keys=['__token__','token','accessToken','authToken'];
  for(const k of keys){const v=localStorage.getItem(k); if(v&&/eyJ/.test(v)) return v;}
  for(let i=0;i<localStorage.length;i++){const k=localStorage.key(i);const v=localStorage.getItem(k); if(v&&/eyJ/.test(v)) return v;}
  return '';
}"""


def jwt_exp(tok):
    """Return the JWT 'exp' (unix seconds) or None if it can't be read."""
    m = TOKEN_RE.search(tok or "")
    if not m:
        return None
    parts = m.group(0).split(".")
    if len(parts) < 2:
        return None
    seg = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return int(json.loads(base64.urlsafe_b64decode(seg)).get("exp", 0)) or None
    except Exception:
        return None


def emit(d):
    print("RESULT " + json.dumps(d), flush=True)


def _save_via_http(token, org_id=None):
    key = KEYFILE.read_text(encoding="utf-8").strip() if KEYFILE.exists() else ""
    body = json.dumps({"token": token, "org_id": org_id}).encode()
    req = urllib.request.Request(
        KAIROS_URL, data=body, method="POST",
        headers={"Content-Type": "application/json", "X-Apna-Connector-Key": key},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def _save_via_sqlite(token):
    """Fallback: write straight into app_settings if the server is down.

    The server reads apna_token from this table on every request, so a direct
    write is picked up immediately. busy_timeout handles the brief window where
    the async server also holds the DB."""
    import sqlite3
    con = sqlite3.connect(str(DB), timeout=10)
    try:
        con.execute("PRAGMA busy_timeout=8000")
        con.execute(
            "INSERT INTO app_settings(key, value, updated_at) VALUES('apna_token', ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=CURRENT_TIMESTAMP",
            (token,),
        )
        con.commit()
    finally:
        con.close()


def save_to_kairos(token, org_id=None):
    """Persist the fresh token. Prefer the running server; fall back to a direct
    DB write so a one-time login is never lost just because the server restarted."""
    try:
        return _save_via_http(token, org_id)
    except Exception as e:
        _save_via_sqlite(token)
        return {"saved": True, "via": "sqlite_fallback", "http_error": str(e)}


async def _banner(page, text):
    try:
        await page.evaluate(
            """(t) => {
                const el=document.createElement('div');
                el.textContent=t;
                el.style.cssText='position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:2147483647;background:#047857;color:#fff;font:700 15px sans-serif;padding:12px 18px;border-radius:8px;box-shadow:0 12px 30px rgba(0,0,0,.3)';
                document.documentElement.appendChild(el);
            }""", text,
        )
    except Exception:
        pass


async def run(login: bool):
    from playwright.async_api import async_playwright

    PROFILE.mkdir(exist_ok=True)
    args = ["--no-first-run", "--no-default-browser-check"]
    if login:
        args.append("--start-maximized")

    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            headless=not login,
            args=args,
            no_viewport=login,
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        try:
            await page.goto("https://employer.apna.co/", wait_until="domcontentloaded", timeout=45000)
        except Exception:
            pass

        # Headed login: give the human up to 20 min. Headless: a token is either
        # there within ~40s or the session is dead and needs a login.
        deadline = time.time() + (20 * 60 if login else 45)
        token = ""
        while time.time() < deadline:
            try:
                token = await page.evaluate(READ_TOKEN_JS)
            except Exception:
                token = ""
            exp = jwt_exp(token)
            if token and exp and exp > time.time() + 3600:
                break
            try:
                if not ctx.pages:  # user closed the window
                    break
            except Exception:
                break
            await asyncio.sleep(3 if login else 4)

        exp = jwt_exp(token)
        if token and exp and exp > time.time():
            jwt = TOKEN_RE.search(token).group(0)
            try:
                save_to_kairos(jwt)
                result = {"ok": True, "expires_at": exp}
                if login:
                    await _banner(page, "Apna Kairos me connect ho gaya ✓ — ye window band kar sakte ho.")
                    await asyncio.sleep(6)
            except Exception as e:
                result = {"ok": False, "reason": f"save_failed: {e}"}
        else:
            result = {"ok": False, "needs_login": True, "reason": "no_valid_token_in_profile"}

        try:
            await ctx.close()
        except Exception:
            pass
        emit(result)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--login", action="store_true", help="open a visible window for one-time OTP login")
    a = ap.parse_args()
    asyncio.run(run(a.login))
