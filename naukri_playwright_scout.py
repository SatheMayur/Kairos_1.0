"""
Kairos — Naukri Playwright Scout (definitive)
=============================================
Drives a REAL logged-in Naukri Resdex session via Playwright + system Chrome to
source candidates and unlock their phone/email — then feeds them into Kairos.

Why this design:
  - Naukri uses Akamai Bot Manager. The anti-bot `bswt` token is injected by
    Naukri's OWN axios interceptor, only for requests its page JS fires. A raw
    fetch (page.evaluate / service worker) has bswt=null -> 403 "Captcha required".
    So we DRIVE THE REAL SEARCH FORM; Naukri fires a properly-tokenised advSearch
    and we read the intercepted response. Contact unlock via page.evaluate is NOT
    bot-gated and works directly.
  - Persistent Chrome profile + fresh cookies seeded from the extension's
    .naukri_cookies.txt => logged in without a manual login each run.

Modes:
  python naukri_playwright_scout.py --job 4         # one-shot: source + push job 4
  python naukri_playwright_scout.py --relay         # daemon: serve Kairos source-mixed
  python naukri_playwright_scout.py --keywords "Sales Manager" --location Surat

RELAY MODE is the scalable one: run it once in the background, then trigger
`POST /api/v1/jobs/<id>/source-mixed` from Kairos. Kairos queues a search, the
relay picks it up (GET /pending-search), runs the UI search + contact unlock, and
posts results (POST /search-done) with the matching id — Kairos then persists the
candidates AND approaches them via phone/WhatsApp/email.
"""

import asyncio
import base64
import json
import sys
import time
import argparse
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Optional

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

# ── Paths / config ──────────────────────────────────────────────────────────
BASE          = Path(__file__).parent
COOKIE_FILE   = BASE / ".naukri_cookies.txt"
PROFILE_DIR   = BASE / ".playwright_naukri_profile"
# Kirti's REAL Chrome profile (has the live Resdex login + Kairos extension). The relay
# prefers this so no separate login is ever needed — but Chrome must be CLOSED for the
# relay to use it (Chrome locks the profile while it's running).
MAIN_CHROME_USER_DATA = Path(r"C:\Users\Kirti.chand\AppData\Local\Google\Chrome\User Data")
MAIN_CHROME_PROFILE   = "Profile 3"
LOG_FILE      = BASE / "scout_live.log"
RESULTS_FILE  = BASE / "scout_results.json"
CAPTURE_FILE  = BASE / "scout_capture_log.json"
TEMPLATE_FILE = BASE / ".naukri_search_template.json"
KAIROS_SERVER = "http://127.0.0.1:8000"

RESDEX_URL      = "https://resdex.naukri.com/v3?activeTab=advSrch"
RECRUITER_LOGIN = "https://www.naukri.com/recruit/login?URL=https://resdex.naukri.com/v3?activeTab=advSrch"
CONTACT_URL_TPL = ("https://resdex.naukri.com/cloudgateway-resdex/"
                   "recruiter-js-profile-services/v0/companies/{cid}/recruiters/{uid}/jsprofile/contactdetails")

PENDING_URL         = f"{KAIROS_SERVER}/api/v1/sourcing/naukri-resdex/pending-search"
DONE_URL            = f"{KAIROS_SERVER}/api/v1/sourcing/naukri-resdex/search-done"
PENDING_CONTACT_URL = f"{KAIROS_SERVER}/api/v1/sourcing/naukri-resdex/pending-contact"
CONTACT_DONE_URL    = f"{KAIROS_SERVER}/api/v1/sourcing/naukri-resdex/contact-done"
PENDING_RESUME_URL  = f"{KAIROS_SERVER}/api/v1/sourcing/naukri-resdex/pending-resume"
RESUME_DONE_URL     = f"{KAIROS_SERVER}/api/v1/sourcing/naukri-resdex/resume-done"
MAX_RESUME_BYTES    = 5 * 1024 * 1024


def _kairos_headers(extra=None):
    """Kairos APIs sit behind owner-auth (RBAC). Mint a session cookie with the same
    signing secret the server uses (shared .env), so relay calls authenticate."""
    headers = dict(extra or {})
    try:
        import sys
        if str(BASE) not in sys.path:
            sys.path.insert(0, str(BASE))
        from app.security import create_session_value, SESSION_COOKIE, owner_auth_is_configured
        if owner_auth_is_configured():
            headers["Cookie"] = f"{SESSION_COOKIE}={create_session_value(username='naukri-relay', role='ADMIN')}"
    except Exception as e:
        logline(f"Kairos auth warning (calls may 401): {e}")
    return headers


def kairos_open(url, data=None, method=None, timeout=10, headers=None):
    """urlopen against the Kairos API with an auth cookie attached."""
    req = urllib.request.Request(url, data=data, headers=_kairos_headers(headers), method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def logline(msg: str):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


# ── Cookie / session helpers ──────────────────────────────────────────────────
def load_cookie_string() -> str:
    if COOKIE_FILE.exists():
        c = COOKIE_FILE.read_text(encoding="utf-8", errors="ignore").strip()
        if "UNPC=" in c:
            return c
    return ""


def parse_cookie_string(cookie_str: str) -> list[dict]:
    cookies = []
    for part in cookie_str.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        eq = part.index("=")
        name, value = part[:eq].strip(), part[eq + 1:].strip()
        if name:
            cookies.append({
                "name": name, "value": value, "domain": ".naukri.com",
                "path": "/", "secure": True, "httpOnly": False, "sameSite": "None",
            })
    return cookies


def extract_session_ids(cookie_str: str) -> tuple[int, str, str]:
    pairs = {}
    for part in cookie_str.split(";"):
        if "=" in part:
            k, _, v = part.strip().partition("=")
            pairs[k.strip()] = v.strip()
    return (int(pairs.get("UNPC", "0") or "0"),
            pairs.get("UNCC", ""),
            pairs.get("lastLoggedInUser", "hr@kgirdharlal.com"))


def keywords_from_job(job: dict) -> list[str]:
    keywords = []
    title = (job.get("title") or "").strip()
    if title:
        core = title.split("–")[0].split("-")[0].strip() or title
        keywords.append(core)
    _skip = ("crm", "excel", "and reporting tools", "powerpoint", "ms excel")
    for sk in (job.get("skills") or []):
        s = (sk or "").strip()
        if not (3 <= len(s) <= 45):
            continue
        if s.lower().startswith(("and ", "or ")) or s.lower() in _skip:
            continue
        keywords.append(s)
    seen, kw = set(), []
    for k in keywords:
        if k.lower() not in seen:
            seen.add(k.lower())
            kw.append(k)
    return kw[:4] or ["Software Developer"]


# ── In-page JS (contact unlock — NOT bot-gated) ────────────────────────────────
_JS_CONTACT = """
async ({url, key, sid}) => {
    const body = JSON.stringify({key, hfFlowName:"search", hiringForId:"", source:"srp", paramString:"", fetchAppInstalledDetails:true, sid});
    try {
        const r = await fetch(url, {
            method: "POST",
            headers: {"Content-Type":"application/json","accept":"application/json","appid":"109","clientid":"d3skt0p","systemid":"employer","origin":"https://resdex.naukri.com","referer":"https://resdex.naukri.com/v3?activeTab=advSrch"},
            credentials: "include", body,
        });
        return { status: r.status, text: await r.text() };
    } catch(e) { return { status: 0, text: "", error: e.message }; }
}
"""

# Refine an existing search to "active in last N days" (activeIn = days). Runs in page
# context (bot-gated, appid 112). Returns recency-filtered tuples — NO contact cost.
_JS_REFINE = """
async ({sid, sidGroupId, activeIn, companyId, userId, email}) => {
    const url = "https://resdex.naukri.com/cloudgateway-resdex/recruiter-js-profile-listing-services/v0/search/results/refineWithoutClusters";
    const body = {
        refineSearchParams: {
            srchOnlyPremiumCandidates:false, immediateAvailability:false, assessedSkillFlagSet:false,
            newCandidatesSearch:false, currency:"rs", employeesIncludeState:"C", designationState:"C",
            filterPreferredCompanies:false, srchOnlyMobileVerified:false, srchOnlyEmailVerified:false,
            srchOnlyCvUploaded:false, womenReturningToWork:false, saveSession:false,
            selectedUgFromYearFromCluster:-1, selectedUgToYearFromCluster:-1, selectedPgFromYearFromCluster:-1,
            selectedPgToYearFromCluster:-1, selectedPpgFromYearFromCluster:-1, selectedPpgToYearFromCluster:-1,
            ugPgCombinationCriteria:true, pgPpgCombinationCriteria:true
        },
        miscellaneousInfo: {
            sid: Number(sid), sidGroupId: sidGroupId, srchOnlySmsableCandidates:false,
            activeIn: activeIn, fetchResumeTuples:true, rdxUserId: String(userId),
            companyId: Number(companyId), rdxUserName: email
        },
        activeIn: activeIn
    };
    try {
        const r = await fetch(url, {
            method:"POST",
            headers:{"accept":"application/json","appid":"112","content-type":"application/json","systemid":"naukriIndia","origin":"https://resdex.naukri.com","referer":"https://resdex.naukri.com/v3/search"},
            credentials:"include", body: JSON.stringify(body),
        });
        return { status: r.status, text: await r.text() };
    } catch(e) { return { status: 0, text: "", error: e.message }; }
}
"""


# ── Browser setup ──────────────────────────────────────────────────────────────
def _kill_stale_profile_chromes():
    """Kill chrome.exe processes still holding OUR dedicated relay profile.

    If a previous relay run dies without closing Chrome, the orphaned Chrome keeps
    the profile locked forever. Every new launch then prints "Opening in existing
    browser session", exits code 1, and the supervisor crash-loops eternally
    (observed 2026-07-09: 113 zombie chromes piled up overnight). Only processes
    whose command line references .playwright_naukri_profile are touched — the
    user's personal Chrome is never affected."""
    import subprocess
    killed = 0
    try:
        out = subprocess.run(
            ["wmic", "process", "where", "name='chrome.exe'",
             "get", "ProcessId,CommandLine", "/format:csv"],
            capture_output=True, text=True, timeout=30,
        ).stdout or ""
        for line in out.splitlines():
            if PROFILE_DIR.name in line:
                pid = line.rsplit(",", 1)[-1].strip()
                if pid.isdigit():
                    subprocess.run(["taskkill", "/PID", pid, "/F"],
                                   capture_output=True, timeout=10)
                    killed += 1
    except Exception as e:
        logline(f"stale-chrome sweep warning: {e}")
    if killed:
        logline(f"Killed {killed} stale Chrome process(es) holding the relay profile.")
        time.sleep(2)
    return killed


async def setup_browser(p):
    """Return (context, page). Dedicated relay profile + fresh cookie seeding — the
    approach that reliably worked. (Using Kirti's real Chrome profile directly isn't
    possible on Chrome 149: it refuses to hand the profile to automation — "Opening in
    existing browser session".)"""
    PROFILE_DIR.mkdir(exist_ok=True)
    logline(f"Launching Chrome (dedicated profile: {PROFILE_DIR.name}) ...")
    launch_kwargs = dict(
        user_data_dir=str(PROFILE_DIR),
        channel="chrome",
        headless=False,
        args=["--disable-blink-features=AutomationControlled",
              "--no-first-run", "--no-default-browser-check", "--start-maximized"],
        no_viewport=True,
    )
    try:
        context = await p.chromium.launch_persistent_context(**launch_kwargs)
    except Exception as e:
        if "existing browser session" not in str(e):
            raise
        # Profile locked by an orphaned Chrome from a dead relay run — sweep and retry.
        logline("Profile locked by a stale Chrome — sweeping and retrying ...")
        _kill_stale_profile_chromes()
        context = await p.chromium.launch_persistent_context(**launch_kwargs)
    page = context.pages[0] if context.pages else await context.new_page()
    cookie_str = load_cookie_string()
    if cookie_str:
        try:
            await context.add_cookies(parse_cookie_string(cookie_str))
            logline("Seeded fresh cookies (mirrors the user's live Naukri login)")
        except Exception as e:
            logline(f"Cookie seed warning: {e}")
    return context, page


async def _is_logged_in(page, timeout_ms: int = 6000) -> bool:
    """TRUE only if the Resdex advanced-search form is actually present — the real
    logged-in signal. A resdex-looking URL alone is NOT enough: a logged-out/expired
    session renders (or redirects to) a login page while the URL can still read as resdex,
    which used to make RELAY READY fire falsely. The keyword box only exists when the
    recruiter is genuinely authenticated."""
    url = (page.url or "").lower()
    if "resdex.naukri.com" not in url or "login" in url:
        return False
    try:
        await page.locator('input[name="ezKeywordsAny"]').first.wait_for(state="visible", timeout=timeout_ms)
        return True
    except Exception:
        return False


async def ensure_logged_in(page) -> bool:
    """Navigate to resdex; wait for a REAL login (search form visible), not just a resdex
    URL. Returns True only when the advanced-search form is actually rendered."""
    logline("Opening resdex.naukri.com ...")
    try:
        await page.goto(RESDEX_URL, wait_until="domcontentloaded", timeout=30000)
    except Exception as e:
        logline(f"goto warning: {e}")
    await asyncio.sleep(3)

    if await _is_logged_in(page):
        logline("On resdex + search form present — genuinely logged in.")
        return True

    # Opening RESDEX_URL while logged out already redirects to the RECRUITER login
    # (www.naukri.com/recruit/login) — the correct page. Only navigate to the recruiter
    # login explicitly if we somehow landed on the wrong (jobseeker) login.
    if "recruit/login" not in (page.url or "").lower():
        try:
            await page.goto(RECRUITER_LOGIN, wait_until="domcontentloaded", timeout=20000)
        except Exception:
            pass
    logline("=" * 60)
    logline("LOG IN to Naukri (RECRUITER / Resdex) in the Chrome window. Waiting up to 5 min ...")
    logline("=" * 60)
    for i in range(100):   # ~100 * 3s = 5 min
        if await _is_logged_in(page, timeout_ms=1200):
            logline(f"Logged in! search form is present (url={page.url[:80]})")
            await asyncio.sleep(2)
            return True
        if i % 8 == 0:
            logline(f"...waiting for login + search form (url={page.url[:60]})")
        await asyncio.sleep(2)
    logline("Login timeout — search form never appeared (still logged out).")
    return False


# ── Form-driven search ─────────────────────────────────────────────────────────
async def _ensure_form(page) -> bool:
    kw = page.locator('input[name="ezKeywordsAny"]').first
    try:
        await kw.wait_for(state="visible", timeout=8000)
        return True
    except Exception:
        pass
    try:
        tab = page.get_by_text("Search candidates", exact=True).first
        if await tab.count():
            await tab.click(timeout=4000)
            await kw.wait_for(state="visible", timeout=8000)
            return True
    except Exception:
        pass
    try:
        await page.goto(RESDEX_URL, wait_until="domcontentloaded", timeout=30000)
        await asyncio.sleep(4)
        await kw.wait_for(state="visible", timeout=15000)
        return True
    except Exception:
        logline("Search form never became visible — session/login issue.")
        return False


async def _fill_suggestor(page, selector, value, label):
    """Type into a Naukri suggestor and commit the first suggestion as an entity."""
    try:
        box = page.locator(selector).first
        await box.click(timeout=6000)
        await box.fill("")
        await box.type(value, delay=50)
        await asyncio.sleep(1.4)
        await page.keyboard.press("ArrowDown")
        await asyncio.sleep(0.3)
        await page.keyboard.press("Enter")
        await asyncio.sleep(0.5)
        return True
    except Exception as e:
        logline(f"{label} entry warning: {e}")
        return False


async def _dismiss_modals(page):
    """Naukri throws modal overlays on top of Resdex (CV-quota confirmations,
    promos, announcements). They sit in #modalRoot and intercept EVERY pointer
    event, so the search-button click retries until timeout and the search dies
    with status=0.

    Clear them WITHOUT ever clicking a confirm/proceed button (confirming the
    CV-quota dialog spends a real view credit). Try Escape + explicit close
    controls first; if the overlay still intercepts, neutralise #modalRoot
    directly in the DOM — that only removes the blocking layer, it never
    confirms anything, so no credit is spent."""
    try:
        overlay = page.locator("#modalRoot .naukri-modal-overlay, #modalRoot .naukUIModalContainer, .naukri-modal-overlay").first
        if not await overlay.count() or not await overlay.is_visible():
            return
        # 1. Escape + safe close controls (never a confirm/proceed button).
        try:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.4)
        except Exception:
            pass
        for sel in ('#modalRoot [aria-label="Close"]', '#modalRoot button:has-text("Cancel")',
                    '#modalRoot [class*="crossIcon"]', '#modalRoot [class*="closeIcon"]',
                    '#modalRoot [class*="close"]'):
            try:
                btn = page.locator(sel).first
                if await btn.count() and await btn.is_visible():
                    await btn.click(timeout=1500)
                    await asyncio.sleep(0.5)
                    break
            except Exception:
                continue
        # 2. Still intercepting? Strip the overlay layer from the DOM. This only
        #    removes the blocking element — it does NOT click any action, so it
        #    cannot spend a CV-view credit. The search form underneath is intact.
        try:
            if await overlay.is_visible():
                await page.evaluate("""() => {
                    const root = document.getElementById('modalRoot');
                    if (root) root.innerHTML = '';
                    document.querySelectorAll('.naukri-modal-overlay, .naukUIModalContainer, .modal-overlay')
                        .forEach(el => el.remove());
                    document.body.style.overflow = 'auto';
                }""")
                await asyncio.sleep(0.3)
                logline("Neutralised a blocking Naukri modal overlay (no credit spent).")
            else:
                logline("Dismissed a Naukri modal overlay that was blocking the page.")
        except Exception:
            pass
    except Exception:
        pass


async def _location_committed(page) -> bool:
    """A committed location suggestor entry becomes a chip and CLEARS the input.
    If the input still holds the typed text, the suggestion dropdown never fired
    and the search would silently run ALL-INDIA (how a Surat job once got
    Hyderabad/Bengaluru candidates saved + contacted). Detect that here."""
    try:
        val = await page.locator('input[name="locations"]').first.input_value()
        return not (val or "").strip()
    except Exception:
        return True   # can't read the input — don't block the search on it


async def ui_search(page, keywords, location, exp_min, exp_max):
    """Drive the search form; return (status, body, req_body, loc_verified)."""
    await _dismiss_modals(page)
    if not await _ensure_form(page):
        return 0, "", None, False
    await asyncio.sleep(1)
    await _dismiss_modals(page)

    for k in keywords:
        await _fill_suggestor(page, 'input[name="ezKeywordsAny"]', k, f"keyword '{k}'")
    loc_verified = True
    if location:
        await _fill_suggestor(page, 'input[name="locations"]', location, "location")
        loc_verified = await _location_committed(page)
        if not loc_verified:
            logline(f"Location '{location}' did NOT commit as a chip — retrying once ...")
            await _fill_suggestor(page, 'input[name="locations"]', location, "location(retry)")
            loc_verified = await _location_committed(page)
            if not loc_verified:
                logline(f"WARNING: location '{location}' still uncommitted — results may be "
                        "ALL-INDIA; tuples will be tagged _location_unverified for Kairos to post-filter.")
    if exp_min is not None:
        try: await page.locator('input[name="minExp"]').first.fill(str(exp_min))
        except Exception: pass
    if exp_max is not None:
        try: await page.locator('input[name="maxExp"]').first.fill(str(exp_max))
        except Exception: pass

    await _dismiss_modals(page)   # a modal can also pop mid-fill — clear it before the click
    try:
        async with page.expect_response(
            lambda r: "advSearch" in r.url and r.request.method == "POST",
            timeout=35000,
        ) as ri:
            await page.locator('#adv-search-btn').first.click(timeout=10000)
        resp = await ri.value
        return resp.status, await resp.text(), (resp.request.post_data or ""), loc_verified
    except Exception as e:
        logline(f"search-click wait error: {e}")
        return 0, "", None, loc_verified


def search_matches_intent(req_body, keywords) -> bool:
    """Verify the fired advSearch used OUR first keyword (guards against a stale
    auto-fired unfiltered search being accepted)."""
    if not req_body or not keywords:
        return False
    return keywords[0].lower() in req_body.lower()


async def search_with_captcha_retry(page, keywords, location, exp_min, exp_max):
    """Run ui_search, handle CAPTCHA, validate intent. Returns (status, body, loc_verified)."""
    status, body, req_body, loc_ok = await ui_search(page, keywords, location, exp_min, exp_max)
    logline(f"UI search: status={status} len={len(body)} "
            f"intent_match={search_matches_intent(req_body, keywords)} loc_verified={loc_ok}")
    attempts = 0
    while status == 403 and "aptcha" in (body or "") and attempts < 3:
        attempts += 1
        logline("=" * 60)
        logline(f"CAPTCHA challenge (attempt {attempts}/3). SOLVE it in the Chrome window.")
        logline("Retrying automatically in 60s ...")
        logline("=" * 60)
        for _ in range(60):
            await asyncio.sleep(1)
        status, body, req_body, loc_ok = await ui_search(page, keywords, location, exp_min, exp_max)
        logline(f"UI search retry {attempts}: status={status} "
                f"intent_match={search_matches_intent(req_body, keywords)} loc_verified={loc_ok}")
    if status == 200 and not search_matches_intent(req_body, keywords):
        logline("WARNING: fired search did not contain our keywords — rejecting "
                "(likely auto-fired/unfiltered). req_body[:200]: " + (req_body or "")[:200])
        return 0, "", loc_ok
    return status, body, loc_ok


# ── Refine to recent (last N days) ─────────────────────────────────────────────
def _find_key(obj, target, depth=0):
    """Recursively find the first value for `target` key in a nested dict/list."""
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k == target and v not in (None, "", 0):
                return v
        for v in obj.values():
            r = _find_key(v, target, depth + 1)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj[:20]:
            r = _find_key(v, target, depth + 1)
            if r is not None:
                return r
    return None


async def refine_recent(page, active_in, company_id, user_id, email, search_body_text=""):
    """After a search, narrow to candidates active in the last `active_in` days using
    refineWithoutClusters. sid + sidGroupId come from the results-page URL, else from the
    advSearch response body. Returns (tuples, total, sid) or None. No contact cost."""
    import urllib.parse as _up
    q = _up.parse_qs(_up.urlparse(page.url).query)
    sid  = (q.get("sid") or [None])[0]
    sgid = (q.get("sidGroupId") or [None])[0]
    # Fall back to the advSearch response body for whatever the URL is missing.
    if (not sid or not sgid) and search_body_text:
        try:
            d = json.loads(search_body_text)
            sid  = sid  or _find_key(d, "sid")
            sgid = sgid or _find_key(d, "sidGroupId")
        except Exception:
            pass
    if not sid or not sgid:
        keys = ""
        try:
            keys = ",".join(list(json.loads(search_body_text).keys())[:25])
        except Exception:
            pass
        logline(f"refine: sid={sid} sidGroupId={sgid} not found (url={page.url[:80]}) resp_keys=[{keys}] — skipping recency filter")
        return None
    rf = await page.evaluate(_JS_REFINE, {
        "sid": str(sid), "sidGroupId": str(sgid), "activeIn": active_in,
        "companyId": company_id, "userId": user_id, "email": email,
    })
    if rf.get("status") != 200:
        logline(f"refine failed status={rf.get('status')} {str(rf.get('text',''))[:150]}")
        return None
    try:
        d = json.loads(rf.get("text", "{}"))
    except Exception:
        return None
    return (d.get("tuples", []) or [], d.get("totalResumes", 0), d.get("sid", sid))


# ── Contact unlock ─────────────────────────────────────────────────────────────
def _known_contact_uids() -> set:
    """uniqueIds of Naukri candidates whose contact is ALREADY in recruitment.db.

    Read-only sqlite peek so a re-run of the same search never re-spends a
    Resdex credit on a profile we already unlocked (2026-07 credit-burn fix).
    Fail-open: any error returns an empty set and the scout behaves as before.
    """
    import sqlite3
    uids = set()
    try:
        con = sqlite3.connect(f"file:{BASE / 'recruitment.db'}?mode=ro", uri=True)
        rows = con.execute(
            "SELECT source_ref FROM candidates WHERE source_ref LIKE 'naukri:%' "
            "AND (COALESCE(phone,'') != '' OR COALESCE(whatsapp,'') != '' OR COALESCE(email,'') != '')"
        ).fetchall()
        con.close()
        for (ref,) in rows:
            parts = (ref or "").split(":")
            if len(parts) >= 2 and parts[1]:
                uids.add(parts[1])
    except Exception as exc:
        logline(f"known-uid check skipped ({exc})")
    return uids


async def fetch_contacts(page, company_id, user_id, tuples, sid):
    """Unlock phone+email for each tuple; mutate with _phone/_email. Returns phones_ok."""
    contact_url = CONTACT_URL_TPL.format(cid=company_id, uid=user_id)
    phones_ok = 0
    known = _known_contact_uids()
    skipped = 0
    for i, t in enumerate(tuples):
        key = t.get("key")
        phone, email_addr = "", ""
        # Idempotency: never re-spend a credit on a profile whose contact we hold.
        if key and str(t.get("uniqueId") or "") in known:
            t["_phone"], t["_email"] = "", ""
            t["_skipped_known"] = True
            skipped += 1
            continue
        if key:
            cr = await page.evaluate(_JS_CONTACT, {"url": contact_url, "key": key, "sid": sid})
            if cr.get("status") == 200:
                try:
                    cd = json.loads(cr.get("text", "{}"))
                    parsed = [pp["number"] for pp in cd.get("parsedPhoneNos", [])
                              if pp.get("validIndianPhoneNumber")]
                    phone = (parsed[0] if parsed else "") or cd.get("phoneNo", "") or cd.get("mobileNo", "")
                    email_addr = cd.get("email", "")
                    if phone:
                        phones_ok += 1
                except Exception:
                    pass
            else:
                logline(f"  contact[{i}] HTTP {cr.get('status')} {str(cr.get('text',''))[:100]}")
        name = t.get("jsUserName") or t.get("resumeTitle") or f"cand-{i}"
        logline(f"  [{i+1}] {str(name)[:36]} | phone={phone or '-'} | email={email_addr or '-'}")
        t["_phone"], t["_email"] = phone, email_addr
        if i < len(tuples) - 1:
            await asyncio.sleep(0.6)
    if skipped:
        logline(f"  {skipped} contact(s) already in Kairos — skipped, no credits spent.")
    return phones_ok


def parse_search_body(body):
    try:
        data = json.loads(body or "{}")
    except Exception:
        data = {}
    return (data.get("tuples", []) or [],
            data.get("totalResumes", 0),
            data.get("sid", 0))


def post_search_done(search_id, tuples, total, error=None, sid=0):
    payload = json.dumps({"search_id": search_id, "tuples": tuples,
                          "total": total, "sid": sid, "via": "relay", "error": error}).encode()
    with kairos_open(DONE_URL, data=payload, method="POST", timeout=20,
                     headers={"Content-Type": "application/json"}) as rsp:
        return rsp.read().decode()[:150]


def post_contact_done(contact_id, phone="", email="", error=None):
    payload = json.dumps({"contact_id": contact_id, "phone": phone or "",
                          "email": email or "", "error": error}).encode()
    with kairos_open(CONTACT_DONE_URL, data=payload, method="POST", timeout=20,
                     headers={"Content-Type": "application/json"}) as rsp:
        return rsp.read().decode()[:150]


def post_resume_done(
    resume_id,
    resume_url="",
    error=None,
    filename=None,
    content_type=None,
    file_base64=None,
    size_bytes=None,
):
    payload_obj = {
        "resume_id": resume_id,
        "resume_url": resume_url or "",
        "filename": filename or "",
        "content_type": content_type or "",
        "file_base64": file_base64 or "",
        "size_bytes": size_bytes or 0,
        "error": error,
    }
    payload = json.dumps(payload_obj).encode()
    with kairos_open(RESUME_DONE_URL, data=payload, method="POST", timeout=20,
                     headers={"Content-Type": "application/json"}) as rsp:
        return rsp.read().decode()[:150]


# Resume/CV link fields Naukri may return in the contactdetails / profile payload.
# The exact key varies by Resdex API version; we probe a broad set and log the raw
# response the first time so the real field can be confirmed on the first live click.
_RESUME_URL_KEYS = (
    "cvLink", "resumeUrl", "resumeLink", "resumeDownloadUrl", "cvUrl",
    "attachedCvUrl", "resume", "cv", "profileUrl", "resumePath", "cvPath",
)


def _extract_resume_url(cd: dict):
    """Pull a resume/CV URL out of a Naukri contactdetails/profile response."""
    if not isinstance(cd, dict):
        return None
    for k in _RESUME_URL_KEYS:
        v = cd.get(k)
        if isinstance(v, str) and v.strip().lower().startswith("http"):
            return v.strip()
    # Sometimes nested under a container.
    for container in ("contactDetail", "data", "profile", "jsProfile"):
        inner = cd.get(container)
        if isinstance(inner, dict):
            got = _extract_resume_url(inner)
            if got:
                return got
    return None


# ── One-shot mode ────────────────────────────────────────────────────────────
def _filename_from_resume_response(resume_url: str, headers: dict) -> str:
    """Best-effort filename from Content-Disposition or URL path."""
    cd = (headers or {}).get("content-disposition") or ""
    m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd, flags=re.I)
    if m:
        name = urllib.parse.unquote(m.group(1)).strip()
    else:
        name = urllib.parse.unquote(urllib.parse.urlparse(resume_url or "").path).rsplit("/", 1)[-1].strip()
    safe = "".join(ch if ch.isalnum() or ch in "._- " else "_" for ch in name).strip(" ._")
    return safe[:180]


async def download_resume_payload(page, resume_url: str) -> dict:
    """Download a returned Naukri CV URL using the authenticated browser context."""
    if not resume_url:
        return {}
    try:
        rsp = await page.context.request.get(
            resume_url,
            headers={"referer": page.url, "accept": "application/pdf,application/msword,*/*"},
            timeout=30000,
        )
        status = rsp.status
        if status < 200 or status >= 300:
            return {"download_error": f"http_{status}"}
        data = await rsp.body()
        if not data:
            return {"download_error": "empty_file"}
        if len(data) > MAX_RESUME_BYTES:
            return {"download_error": f"too_large_{len(data)}"}
        headers = dict(rsp.headers or {})
        content_type = headers.get("content-type", "")
        if "text/html" in content_type.lower() and b"<html" in data[:500].lower():
            return {"download_error": "html_response"}
        return {
            "filename": _filename_from_resume_response(resume_url, headers),
            "content_type": content_type,
            "file_base64": base64.b64encode(data).decode("ascii"),
            "size_bytes": len(data),
        }
    except Exception as e:
        return {"download_error": f"exception: {str(e)[:120]}"}


async def run_scout(keywords, location, exp_min=None, exp_max=None, limit=20,
                    job_id=None, search_id=None):
    from playwright.async_api import async_playwright
    cookie_str = load_cookie_string()
    company_id, user_id, email = extract_session_ids(cookie_str)
    logline(f"Company={company_id} User={user_id} | keywords={keywords} location={location}")

    async with async_playwright() as p:
        context, page = await setup_browser(p)
        if not await ensure_logged_in(page):
            await context.close()
            return None

        status, body, _loc_ok = await search_with_captcha_retry(page, keywords, location, exp_min, exp_max)
        if status != 200 or not body:
            logline(f"Search FAILED (status={status}).")
            await context.close()
            return {"status": "blocked"}

        tuples, total, sid = parse_search_body(body)
        logline(f"Found {len(tuples)}/{total} candidates (sid={sid})")
        phones_ok = await fetch_contacts(page, company_id, user_id, tuples, sid)
        logline(f"DONE: {len(tuples)} candidates, {phones_ok} phones fetched")

        results_payload = json.dumps(
            {"keywords": keywords, "location": location, "total": total,
             "fetched": len(tuples), "phones_ok": phones_ok, "job_id": job_id,
             "sid": sid, "candidates": tuples}, indent=2, ensure_ascii=False)
        RESULTS_FILE.write_text(results_payload, encoding="utf-8")
        # Append-only evidence copy: RESULTS_FILE gets overwritten by every run —
        # the 2026-07 credit burn was unreconcilable because unlocked contacts
        # only lived in that one file. Keep a timestamped copy per run.
        try:
            archive_dir = BASE / "recordings" / "results"
            archive_dir.mkdir(parents=True, exist_ok=True)
            (archive_dir / f"scout_results_{time.strftime('%Y%m%d_%H%M%S')}.json").write_text(
                results_payload, encoding="utf-8")
        except Exception as e:
            logline(f"results archive copy failed: {e}")

        # Push: if a search_id was given (relay), use it; else best-effort job push.
        push_id = search_id or (f"playwright_{job_id}_{int(time.time())}" if job_id else None)
        if push_id and tuples:
            try:
                logline(f"Pushed to Kairos: {post_search_done(push_id, tuples, total)}")
            except Exception as e:
                logline(f"Kairos push failed: {e}")

        await asyncio.sleep(2)
        await context.close()
        return {"fetched": len(tuples), "phones_ok": phones_ok, "total": total}


# ── Relay daemon mode ──────────────────────────────────────────────────────────
_SINGLETON_SOCK = None   # module-level so the bound port lives as long as the process


def _acquire_relay_singleton() -> bool:
    """Bind a localhost port as a process-wide mutex. If ANOTHER relay already
    holds it, we must NOT start: two relays share one Chrome profile, so the
    second launch kills/steals the first one's browser mid-search (observed
    2026-07-09 when a manually-started relay_service.bat ran alongside the
    KairosNaukriRelay scheduled task — searches died with status_0/status_400).
    A socket (unlike a lockfile) is released by the OS the instant the process
    dies, so there is no stale-lock problem."""
    global _SINGLETON_SOCK
    import socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 47831))
        s.listen(1)
        _SINGLETON_SOCK = s
        return True
    except OSError:
        s.close()
        return False


async def run_relay(poll_interval=2.0):
    """Serve Kairos source-mixed: poll pending-search, run UI search + contacts,
    post results back with the matching id. Keeps ONE browser open."""
    from playwright.async_api import async_playwright
    if not _acquire_relay_singleton():
        logline("Another relay instance is already running — this one exits (singleton). "
                "If you started relay_service.bat manually, close that window; the "
                "KairosNaukriRelay scheduled task already keeps a relay alive.")
        await asyncio.sleep(30)   # keep a duplicate supervisor from hot-looping
        raise SystemExit(0)
    cookie_str = load_cookie_string()
    company_id, user_id, email = extract_session_ids(cookie_str)
    logline(f"RELAY MODE | Company={company_id} User={user_id}")

    async def reseed_cookies():
        cs = load_cookie_string()
        if cs:
            try:
                await context.add_cookies(parse_cookie_string(cs))
            except Exception:
                pass

    async def ensure_page_alive():
        """The relay tab can be closed by the user (or crash) while the loop keeps
        polling a dead Page object — page.url then returns a stale URL forever and
        goto raises 'Target page ... has been closed'. Reopen a tab in the same
        context; if the whole browser is gone, exit so the supervisor relaunches."""
        nonlocal page
        try:
            if page and not page.is_closed():
                return
        except Exception:
            pass
        logline("Relay tab was closed — opening a fresh tab in the same Chrome ...")
        try:
            page = await context.new_page()
        except Exception as e:
            logline(f"Browser itself is gone ({e}) — exiting; supervisor will relaunch a fresh Chrome.")
            raise SystemExit(3)

    async def relogin_loop():
        """Block until logged in; keeps retrying forever (daemon-safe). Startup only."""
        while True:
            await ensure_page_alive()
            await reseed_cookies()
            if await ensure_logged_in(page):
                return
            logline("Still not logged in — log into Naukri in the Chrome window. Retrying in 30s.")
            await asyncio.sleep(30)

    async def quick_recover():
        """Fast mid-serve session recovery: reseed fresh cookies, reload resdex, brief
        wait. Returns True only if the SEARCH FORM is actually back (real login), not just
        a resdex URL. Bounded (~15s) — NOT the 5-min startup wait."""
        await reseed_cookies()
        try:
            await page.goto(RESDEX_URL, wait_until="domcontentloaded", timeout=30000)
        except Exception:
            pass
        for _ in range(6):
            if await _is_logged_in(page, timeout_ms=1500):
                return True
            await asyncio.sleep(1)
        return False

    async with async_playwright() as p:
        context, page = await setup_browser(p)
        # Re-extract session ids on each login (company/user may change if re-login differs)
        nonlocal_ids = {"cid": company_id, "uid": user_id}
        await relogin_loop()
        cs2 = load_cookie_string()
        if cs2:
            nonlocal_ids["cid"], nonlocal_ids["uid"], _ = extract_session_ids(cs2)

        logline("=" * 60)
        logline("RELAY READY. Trigger source-mixed from Kairos; I'll serve searches.")
        logline("Keep this window open. Ctrl+C to stop.")
        logline("=" * 60)

        async def heartbeat_loop():
            """The LIVE badge marks the relay dead after 10s without a pending-search
            poll — but a busy serve stops the main loop from polling for its whole
            duration, so the badge used to flicker to 'not running' mid-search. Keep
            the heartbeat fresh from a side task (GET only reads the queue head)."""
            while True:
                try:
                    await asyncio.to_thread(lambda: kairos_open(PENDING_URL, timeout=5).close())
                except Exception:
                    pass
                await asyncio.sleep(4)

        asyncio.create_task(heartbeat_loop())

        # One full serve (search + contacts) for a queued request. Returns a status str.
        # Uses BOUNDED re-login (ensure_logged_in returns after ~5 min max) inside a serve
        # so a permanent login failure can't spin this coroutine forever.
        async def serve_one(pending):
            sid_req = pending.get("id")
            kws = pending.get("keywords") or []
            if isinstance(kws, str):
                kws = [kws]
            loc, exp_min, exp_max = pending.get("location"), pending.get("experience_min"), pending.get("experience_max")
            active_in = pending.get("active_in")       # int or [7,15] => recency window(s)
            skip_contacts = bool(pending.get("skip_contacts"))
            lim = int(pending.get("limit") or 40)
            logline(f"--- Serving id={sid_req} kw={kws} loc={loc} active_in={active_in} skip_contacts={skip_contacts} ---")

            # Session drifted off resdex — fast bounded recovery before searching.
            if "resdex.naukri.com" not in page.url:
                logline("Session drifted off resdex — quick recover ...")
                if not await quick_recover():
                    post_search_done(sid_req, [], 0, error="scout_relogin_failed")
                    return "relogin_failed"
                cs3 = load_cookie_string()
                if cs3:
                    nonlocal_ids["cid"], nonlocal_ids["uid"], _ = extract_session_ids(cs3)

            status, body, loc_ok = await search_with_captcha_retry(page, kws, loc, exp_min, exp_max)
            if (status != 200 or not body) and ("login" in page.url.lower() or "resdex.naukri.com" not in page.url):
                logline("Bounced to login mid-search — quick recover, retrying once ...")
                if await quick_recover():
                    status, body, loc_ok = await search_with_captcha_retry(page, kws, loc, exp_min, exp_max)
            if status != 200 or not body:
                logline(f"Search failed (status={status}); reporting error to Kairos.")
                post_search_done(sid_req, [], 0, error=f"scout_search_failed_status_{status}")
                return "search_failed"

            tuples, total, sid = parse_search_body(body)
            if loc and not loc_ok:
                # Location filter never committed — these may be ALL-INDIA results.
                # Tag every tuple; Kairos classifies candidate-vs-job location on
                # save anyway, so mismatches are quarantined instead of shortlisted.
                for t in tuples:
                    if isinstance(t, dict):
                        t["_location_unverified"] = True
            if sid:
                nonlocal_ids["last_sid"] = sid   # reused for on-demand contact unlocks
            logline(f"Found {len(tuples)}/{total} (sid={sid})")

            # Recency filter via refineWithoutClusters. active_in may be a single int
            # (e.g. 15) or a list of windows (e.g. [7, 15]). For a list we refine each
            # window and MERGE freshest-first: last-7-day candidates on top, then the
            # additional 8-15 day ones. Each tuple is tagged with _recency_days.
            if active_in:
                await asyncio.sleep(1)  # let the results page settle so its URL has sidGroupId
                windows = active_in if isinstance(active_in, list) else [active_in]
                windows = sorted({int(w) for w in windows})   # freshest (smallest) first
                merged, order = {}, []
                for w in windows:
                    refined = await refine_recent(page, w, nonlocal_ids["cid"], nonlocal_ids["uid"], email, body)
                    if not refined:
                        continue
                    r_tuples, _r_total, r_sid = refined
                    if r_sid:
                        sid = r_sid
                    added = 0
                    for t in r_tuples:
                        k = t.get("key")
                        if k and k not in merged:
                            t["_recency_days"] = w
                            merged[k] = t
                            order.append(k)
                            added += 1
                    logline(f"Refined to last {w} days: {len(r_tuples)} tuples (+{added} new unique)")
                if merged:
                    tuples = [merged[k] for k in order][:lim]   # keep the freshest `lim`
                    total = len(tuples)
                    logline(f"Merged recency windows {windows}: {len(merged)} unique -> capped to {len(tuples)} (freshest first)")

            # Contact unlock (skipped when skip_contacts — saves Naukri view quota).
            if skip_contacts:
                logline(f"skip_contacts=True — NOT unlocking contacts ({len(tuples)} tuples).")
            else:
                phones_ok = await fetch_contacts(page, nonlocal_ids["cid"], nonlocal_ids["uid"], tuples, sid)
                logline(f"Contacts: {phones_ok}/{len(tuples)} phones.")

            resp = post_search_done(sid_req, tuples, total, sid=sid)
            logline(f"Served id={sid_req} -> Kairos: {resp}")
            return "ok"

        # Serve a single on-demand contact unlock (user clicked "Get contact").
        async def serve_contact(pending):
            cid = pending.get("id")
            key = pending.get("key")
            # Prefer the frontend's sid; fall back to the relay's most recent search sid
            # (fresh candidates need a valid search session; sid may not propagate cleanly).
            csid = pending.get("sid") or nonlocal_ids.get("last_sid") or 0
            logline(f"--- Contact request id={cid} key={str(key)[:16]}... sid={csid} ---")
            if "resdex.naukri.com" not in page.url:
                if not await quick_recover():
                    post_contact_done(cid, error="scout_relogin_failed")
                    return
            contact_url = CONTACT_URL_TPL.format(cid=nonlocal_ids["cid"], uid=nonlocal_ids["uid"])
            cr = await page.evaluate(_JS_CONTACT, {"url": contact_url, "key": key, "sid": csid})
            phone, email_addr = "", ""
            if cr.get("status") == 200:
                try:
                    cd = json.loads(cr.get("text", "{}"))
                    parsed = [pp["number"] for pp in cd.get("parsedPhoneNos", [])
                              if pp.get("validIndianPhoneNumber")]
                    phone = (parsed[0] if parsed else "") or cd.get("phoneNo", "") or cd.get("mobileNo", "")
                    email_addr = cd.get("email", "")
                except Exception:
                    pass
                logline(f"Contact id={cid}: phone={phone or '-'} email={email_addr or '-'}")
                post_contact_done(cid, phone=phone, email=email_addr)
            else:
                logline(f"Contact id={cid} HTTP {cr.get('status')}: {str(cr.get('text',''))[:120]}")
                post_contact_done(cid, error=f"http_{cr.get('status')}")

        # Serve a single on-demand resume fetch (user clicked "Get Resume").
        # Uses the same contactdetails call that unlocks a candidate — the CV link
        # rides along in that response — so it costs the same single view credit.
        async def serve_resume(pending):
            rid = pending.get("id")
            key = pending.get("key")
            rsid = pending.get("sid") or nonlocal_ids.get("last_sid") or 0
            logline(f"--- Resume request id={rid} key={str(key)[:16]}... sid={rsid} ---")
            if "resdex.naukri.com" not in page.url:
                if not await quick_recover():
                    post_resume_done(rid, error="scout_relogin_failed")
                    return
            contact_url = CONTACT_URL_TPL.format(cid=nonlocal_ids["cid"], uid=nonlocal_ids["uid"])
            cr = await page.evaluate(_JS_CONTACT, {"url": contact_url, "key": key, "sid": rsid})
            if cr.get("status") == 200:
                resume_url = None
                resume_file = {}
                try:
                    cd = json.loads(cr.get("text", "{}"))
                    resume_url = _extract_resume_url(cd)
                    if not resume_url:
                        # Field name unknown for this Resdex version — log the raw
                        # response ONCE so the exact key can be identified, then map it.
                        logline(f"Resume id={rid}: no known CV field. Raw keys: "
                                f"{list(cd.keys())[:20]}")
                        logline(f"Resume id={rid} raw response (first 800 chars): "
                                f"{str(cr.get('text',''))[:800]}")
                except Exception as e:
                    logline(f"Resume id={rid} parse error: {e}")
                if resume_url:
                    resume_file = await download_resume_payload(page, resume_url)
                    if resume_file.get("download_error"):
                        logline(f"Resume id={rid}: download skipped ({resume_file['download_error']})")
                        resume_file = {}
                    elif resume_file.get("file_base64"):
                        logline(f"Resume id={rid}: downloaded {resume_file.get('size_bytes', 0)} bytes")
                logline(f"Resume id={rid}: url={resume_url or '-'}")
                post_resume_done(rid, resume_url=resume_url or "", **resume_file)
            else:
                logline(f"Resume id={rid} HTTP {cr.get('status')}: {str(cr.get('text',''))[:120]}")
                post_resume_done(rid, error=f"http_{cr.get('status')}")

        served = 0
        while True:
            await ensure_page_alive()
            # 1) On-demand contact requests first (fast, user is waiting on a click).
            contact_pending = None
            try:
                with kairos_open(PENDING_CONTACT_URL, timeout=10) as r:
                    contact_pending = json.loads(r.read().decode()).get("pending")
            except Exception:
                pass
            if contact_pending:
                cid = contact_pending.get("id")
                try:
                    await asyncio.wait_for(serve_contact(contact_pending), timeout=90)
                except Exception as e:
                    logline(f"Contact serve error id={cid}: {e}")
                    try:
                        post_contact_done(cid, error=f"exception: {str(e)[:120]}")
                    except Exception:
                        pass
                await asyncio.sleep(0.3)
                continue

            # 1b) On-demand resume requests (also user-initiated clicks).
            resume_pending = None
            try:
                with kairos_open(PENDING_RESUME_URL, timeout=10) as r:
                    resume_pending = json.loads(r.read().decode()).get("pending")
            except Exception:
                pass
            if resume_pending:
                rid = resume_pending.get("id")
                try:
                    await asyncio.wait_for(serve_resume(resume_pending), timeout=90)
                except Exception as e:
                    logline(f"Resume serve error id={rid}: {e}")
                    try:
                        post_resume_done(rid, error=f"exception: {str(e)[:120]}")
                    except Exception:
                        pass
                await asyncio.sleep(0.3)
                continue

            # 2) Search requests.
            pending = None
            try:
                with kairos_open(PENDING_URL, timeout=10) as r:
                    pending = json.loads(r.read().decode()).get("pending")
            except Exception:
                pass

            if not pending:
                await asyncio.sleep(poll_interval)
                continue

            sid_req = pending.get("id")
            try:
                # Hard cap a single serve so a wedged browser/network can't block forever.
                # (The supervisor .bat restarts the process only when it EXITS; this keeps
                # the loop itself from hanging so the relay stays responsive.)
                result = await asyncio.wait_for(serve_one(pending), timeout=300)
                if result == "ok":
                    served += 1
                    logline(f"(total served: {served})")
            except asyncio.TimeoutError:
                logline(f"Serve TIMED OUT (>300s) for id={sid_req} — recovering page, continuing.")
                try:
                    post_search_done(sid_req, [], 0, error="scout_serve_timeout")
                except Exception:
                    pass
                try:
                    await page.goto(RESDEX_URL, wait_until="domcontentloaded", timeout=30000)
                except Exception:
                    pass
            except Exception as e:
                logline(f"Relay error for id={sid_req}: {e}")
                try:
                    post_search_done(sid_req, [], 0, error=f"scout_exception: {str(e)[:150]}")
                except Exception:
                    pass
            await asyncio.sleep(poll_interval)


# ── Job loader ───────────────────────────────────────────────────────────────
async def run_for_job(job_id: int):
    try:
        with kairos_open(f"{KAIROS_SERVER}/api/v1/jobs/{job_id}", timeout=10) as r:
            job = json.loads(r.read().decode())
    except Exception as e:
        logline(f"Could not load job {job_id}: {e}")
        return None
    keywords = keywords_from_job(job)
    location = job.get("location") or job.get("city") or "India"
    logline(f"Job {job_id}: {job.get('title')} @ {location}")
    return await run_scout(keywords, location, job.get("experience_min"),
                           job.get("experience_max"), job.get("naukri_limit") or 20, job_id)


# ── CLI ─────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Kairos Naukri Playwright Scout")
    ap.add_argument("--job", type=int)
    ap.add_argument("--keywords", type=str)
    ap.add_argument("--location", type=str, default="Surat")
    ap.add_argument("--exp-min", type=int)
    ap.add_argument("--exp-max", type=int)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--relay", action="store_true", help="Run as a daemon serving Kairos source-mixed")
    args = ap.parse_args()

    try:
        LOG_FILE.write_text("", encoding="utf-8")
    except Exception:
        pass

    if args.relay:
        asyncio.run(run_relay())
    elif args.job:
        asyncio.run(run_for_job(args.job))
    else:
        kws = [k.strip() for k in (args.keywords or "Sales Manager").split(",") if k.strip()]
        asyncio.run(run_scout(kws, args.location, args.exp_min, args.exp_max, args.limit))
