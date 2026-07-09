"""One-shot helper: open a browser with the Kairos extension loaded on the Apna
login page, wait until the extension pushes a FRESH token to Kairos, then close.

Run:  python apna_login_helper.py
The user just logs into employer.apna.co in the window; token capture + save is
automatic (extension -> POST /api/v1/import/apna-token-extension). We watch the
DB until the saved token's exp is in the future, print TOKEN_FRESH, and exit.

Uses Playwright's bundled Chromium (NOT branded Chrome: Chrome 137+ removed
--load-extension support, real Chrome would silently ignore the extension).
"""
import asyncio
import base64
import json
import sqlite3
import sys
import time
from pathlib import Path

BASE = Path(__file__).parent
EXT = BASE / "naukri_spy_extension"
PROFILE = BASE / ".apna_login_profile"
DB = BASE / "recruitment.db"

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass


def token_exp_from_db() -> float:
    try:
        con = sqlite3.connect(str(DB))
        row = con.execute("SELECT value FROM app_settings WHERE key='apna_token'").fetchone()
        con.close()
        if not row or not row[0]:
            return 0.0
        p = row[0].split(".")[1]
        payload = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
        return float(payload.get("exp", 0))
    except Exception:
        return 0.0


async def main():
    from playwright.async_api import async_playwright
    PROFILE.mkdir(exist_ok=True)
    start_exp = token_exp_from_db()
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            headless=False,
            args=[
                f"--disable-extensions-except={EXT}",
                f"--load-extension={EXT}",
                "--no-first-run", "--no-default-browser-check", "--start-maximized",
            ],
            no_viewport=True,
        )
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        await page.goto("https://employer.apna.co/", wait_until="domcontentloaded")
        print("Window open — waiting for Apna login (max 20 min) ...", flush=True)

        deadline = time.time() + 20 * 60
        fresh = False
        while time.time() < deadline:
            await asyncio.sleep(5)
            exp = token_exp_from_db()
            if exp > time.time() + 3600 and exp != start_exp:
                fresh = True
                break
            try:
                if not ctx.pages:  # user closed the window
                    break
            except Exception:
                break

        if fresh:
            exp = token_exp_from_db()
            print("TOKEN_FRESH — expires", time.strftime("%Y-%m-%d %H:%M", time.localtime(exp)), flush=True)
            try:
                pg = ctx.pages[0] if ctx.pages else None
                if pg:
                    await pg.evaluate("""() => {
                        const el = document.createElement('div');
                        el.textContent = 'Apna token Kairos me save ho gaya ✓ — ye window band kar sakte ho.';
                        el.style.cssText = 'position:fixed;top:16px;left:50%;transform:translateX(-50%);z-index:2147483647;background:#047857;color:#fff;font:700 15px sans-serif;padding:12px 18px;border-radius:8px;box-shadow:0 12px 30px rgba(0,0,0,.3)';
                        document.documentElement.appendChild(el);
                    }""")
                await asyncio.sleep(8)
            except Exception:
                pass
            await ctx.close()
        else:
            print("TOKEN_NOT_REFRESHED (window closed or timeout)", flush=True)
            try:
                await ctx.close()
            except Exception:
                pass


if __name__ == "__main__":
    asyncio.run(main())
