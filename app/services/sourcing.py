"""Sourcing service — orchestrates all portal adapters and persists candidates.

This is the ONLY place that calls adapters and writes to the candidates table.
"""
import asyncio
import re
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from app.adapters.base import RawCandidate
from app.adapters.registry import get_registry
from app.models.candidate import Candidate
from app.models.job import Job
from app.services.scoring import score_candidate
from app.models.shortlist import ADVANCED_STATUSES, ShortlistEntry, ShortlistStatus
from app.utils.logging import get_logger

logger = get_logger(__name__)


_TITLE_STOP_WORDS = {
    "and", "or", "the", "for", "with", "role", "job", "sr", "jr", "senior", "junior",
}

_GENERIC_ROLE_WORDS = {
    "engineer", "developer", "dev", "manager", "lead", "executive", "specialist",
    "associate", "officer",
}

_TITLE_SYNONYMS = {
    "ai": ["artificial intelligence", "machine learning", "ml"],
    "automation": ["process automation", "ai automation", "rpa"],
    "ml": ["machine learning", "ai", "artificial intelligence"],
}


# ── JD / title → Apna-style search keywords ───────────────────────────────────
# Apna's search box is best fed 1-3 SHORT noun phrases (e.g. "AI Engineer",
# "Process Automation", "Python Developer") — exactly what a recruiter types
# manually. Long descriptive titles ("AI & Process Automation Engineer") match
# poorly because Apna does substring matching on the candidate's stated role.

_JD_ROLE_PATTERNS = [
    # Common AI/ML/engineering role phrases — ordered most-specific → most-generic.
    r"\b(ai|ml|machine learning|artificial intelligence)\s+(engineer|developer|specialist|lead)\b",
    r"\b(data|backend|frontend|full[\s-]?stack|software|devops|cloud|mobile|ios|android)\s+(engineer|developer)\b",
    r"\b(product|project|engineering|operations|marketing|sales|hr|recruitment)\s+(manager|lead|head)\b",
    r"\b(business|data|financial|marketing|sales)\s+(analyst|associate)\b",
    r"\b(react|node|python|java|django|flask|fastapi|react native|flutter)\s+(developer|engineer)\b",
    r"\b(process|workflow|rpa|test|qa|automation)\s+(automation|engineer|developer|specialist|tester)\b",
    r"\b(ui|ux|product|graphic|web)\s+(designer|design lead)\b",
    r"\b(chartered accountant|ca|cfo|controller|finance manager|accountant)\b",
    r"\b(content writer|copywriter|technical writer|seo specialist|digital marketer)\b",
    r"\b(sales executive|account manager|bd manager|business development)\b",
]


def jd_to_search_keywords(title: str | None, description: str | None,
                          skills: list[str] | None) -> list[str]:
    """Extract 2-4 Apna-friendly keyword phrases from title + JD + skills.

    Strategy:
      1. Pull short role phrases from the title via known patterns ("AI Engineer",
         "Process Automation Engineer"). These match Apna's candidate roles best.
      2. Add the top 2 listed skills as-is (e.g. "Python", "LangChain").
      3. Scan the JD description for the same role patterns — JD often contains
         a clean role phrase even when the title is wordy.
      4. Deduplicate (case-insensitive), preserve order (most-specific first),
         cap at 4 keywords (Apna's UI shows 3-4 keywords max).
    """
    out: list[str] = []
    seen: set[str] = set()

    # Acronyms that should stay UPPERCASE (str.title() would mangle these).
    _UPPER_ACRONYMS = {"ai", "ml", "ui", "ux", "qa", "rpa", "ca", "cfo", "hr",
                       "sql", "seo", "bd", "ios"}

    def _smart_title(s: str) -> str:
        return " ".join(
            w.upper() if w.lower() in _UPPER_ACRONYMS else w.capitalize()
            for w in s.split()
        )

    def add(term: str | None) -> None:
        if not term:
            return
        cleaned = re.sub(r"\s+", " ", str(term).strip())
        # Drop stand-alone connector words like "&", "and", "/" which aren't searchable.
        if not cleaned or cleaned.lower() in {"&", "and", "or", "/"}:
            return
        # Re-case generated phrases (from regex matches on lowercased text) so
        # acronyms render properly. Skip phrases the caller passed in already-cased
        # (e.g. skills like "LangChain") — those come through as-is.
        if cleaned.islower():
            cleaned = _smart_title(cleaned)
        key = cleaned.lower()
        if key in seen:
            return
        seen.add(key)
        out.append(cleaned)

    # 1) Title → match against role patterns first
    title_text = (title or "").strip()
    if title_text:
        title_l = title_text.lower()
        for pat in _JD_ROLE_PATTERNS:
            m = re.search(pat, title_l)
            if m:
                add(m.group(0))
                break  # one role-phrase per title is enough

        # Special case: titles like "AI & Process Automation Engineer" — extract
        # "AI Engineer" by pairing the first specialty token with the trailing role.
        # This produces a SECOND keyword on top of the pattern match above.
        ai_match = re.search(
            r"\b(ai|ml|data|cloud|devops|backend|frontend|full[\s-]?stack)\b.*?\b(engineer|developer|specialist|analyst|manager|lead)\b",
            title_l,
        )
        if ai_match:
            add(f"{ai_match.group(1)} {ai_match.group(2)}")

    # 2) Top listed skills — Apna matches these directly against candidate skills
    for s in (skills or [])[:2]:
        add(s)

    # 3) JD description → look for role phrases (often more accurate than title)
    desc_text = (description or "").strip()
    if desc_text:
        desc_l = desc_text.lower()
        for pat in _JD_ROLE_PATTERNS:
            for m in re.finditer(pat, desc_l):
                add(m.group(0))
                if len(out) >= 4:
                    break
            if len(out) >= 4:
                break

    # 4) Fallback if NOTHING matched — take the first 2-3 meaningful title words
    if not out and title_text:
        words = [w for w in title_text.split()
                 if len(w) > 1 and w.lower() not in _TITLE_STOP_WORDS][:3]
        if words:
            add(" ".join(words))

    return out[:4]


def job_title_search_terms(title: str | None) -> list[str]:
    """Build broad-but-relevant role terms from a job title."""
    normalized = re.sub(r"[^a-z0-9]+", " ", (title or "").lower()).strip()
    if not normalized:
        return []

    tokens = [
        token for token in normalized.split()
        if len(token) > 1 and token not in _TITLE_STOP_WORDS
    ]
    terms: list[str] = []

    def add(term: str) -> None:
        term = re.sub(r"\s+", " ", term.strip().lower())
        if term and term not in terms:
            terms.append(term)

    for size in (3, 2):
        for index in range(0, max(len(tokens) - size + 1, 0)):
            add(" ".join(tokens[index:index + size]))

    specific_tokens = [token for token in tokens if token not in _GENERIC_ROLE_WORDS]
    for token in specific_tokens or tokens:
        add(token)
        for synonym in _TITLE_SYNONYMS.get(token, []):
            add(synonym)

    return terms


def location_search_terms(location: str | None) -> list[str]:
    normalized = (location or "").lower()
    parts = [part.strip() for part in normalized.split(",") if part.strip()]
    whole = re.sub(r"\s+", " ", normalized).strip()
    terms = []
    for term in [whole, *parts]:
        if term and term not in terms:
            terms.append(term)
    return terms


def _portal_keywords_for_job(job: Job) -> list[str]:
    terms: list[str] = []
    for value in [*(job.skills or []), *job_title_search_terms(job.title)]:
        value = str(value or "").strip()
        if value and value.lower() not in {term.lower() for term in terms}:
            terms.append(value)
    return terms or ([job.title] if job.title else [])


async def source_candidates_for_job(
    job: Job, db: AsyncSession, *, auto_outreach: bool = False
) -> list[ShortlistEntry]:
    """Search all active adapters for candidates matching the job, then score and persist.

    Returns the resulting ShortlistEntry rows. When ``auto_outreach`` is True and
    the owner has auto-outreach enabled, freshly-sourced reachable good matches are
    contacted immediately (the on-add automation); never raises because of it.
    """
    # Only ACTIVE openings get sourced — pulling candidates into a paused or
    # closed job's pipeline just queues people nobody intends to contact.
    if getattr(job.status, "value", job.status) != "ACTIVE":
        logger.warning("Sourcing refused: job %d (%s) is %s, not ACTIVE",
                       job.id, job.title, job.status)
        return []

    registry = get_registry()
    keywords = (job.skills or []) + ([job.title] if job.title else [])

    # Fan out to all adapters concurrently
    tasks = [
        adapter.search(
            keywords=keywords,
            location=job.location,
            experience_min=job.experience_min,
            experience_max=job.experience_max,
            limit=20,
        )
        for adapter in registry.values()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)

    raw_candidates: list[RawCandidate] = []
    for adapter_name, result in zip(registry.keys(), results):
        if isinstance(result, Exception):
            logger.warning("Adapter %s failed: %s", adapter_name, result)
        else:
            raw_candidates.extend(result)

    # Apna live search — only available if a token has been saved server-side
    # (via the Import page → "Save token"). The registry can't hold it because the
    # token isn't an env var, so we look it up per-run from the DB and run Apna here.
    apna_raw = await _source_from_apna(job, keywords, db)
    raw_candidates.extend(apna_raw)

    # Location post-filter: drop candidates clearly from the wrong city.
    # Candidates with no location field are kept (scored lower, not discarded).
    if job.location:
        job_city = job.location.lower().split(",")[0].strip()  # "Surat" from "Surat, Gujarat"
        before = len(raw_candidates)
        raw_candidates = [
            r for r in raw_candidates
            if not r.location or job_city in r.location.lower()
        ]
        dropped = before - len(raw_candidates)
        if dropped:
            logger.info(
                "Location filter: dropped %d candidates not in '%s' for job %d",
                dropped, job_city, job.id,
            )

    logger.info("Sourced %d raw candidates for job %d", len(raw_candidates), job.id)

    # Business rule (Kirti): sourcing requires BOTH a phone number AND an email.
    # Without both, we don't source the candidate — they can't be reached on our
    # two channels (WhatsApp + email), so they don't enter the system.
    from app.services.data_quality import has_email_and_phone
    before = len(raw_candidates)
    raw_candidates = [
        r for r in raw_candidates
        if has_email_and_phone(r.email, r.phone, r.whatsapp)
    ]
    skipped_no_contact = before - len(raw_candidates)
    if skipped_no_contact:
        logger.info("Skipped %d candidates missing phone and/or email for job %d (not sourced)",
                    skipped_no_contact, job.id)

    entries: list[ShortlistEntry] = []
    for raw in raw_candidates:
        candidate = await _upsert_candidate(raw, db)
        entry = await _score_and_shortlist(candidate, job, db)
        if entry:
            entries.append(entry)

    await db.flush()

    # On-add automation: contact the good, reachable matches we just sourced.
    if auto_outreach:
        from app.services.auto_outreach import auto_outreach_after_sourcing
        await auto_outreach_after_sourcing(db, job, entries)
        await db.flush()

    return entries


async def source_candidates_for_job_live_import(
    job: Job, db: AsyncSession, *, limit: int = 20
) -> list[ShortlistEntry]:
    """Search live portals and import matches without scoring or contact gating."""
    entries, _ = await source_candidates_for_job_live_import_with_retry(job, db, limit=limit, max_attempts=1)
    return entries


async def _live_import_single_pass(
    job: Job, db: AsyncSession, keywords: list[str], location: str | None, limit: int
) -> list[ShortlistEntry]:
    """One search pass with specific keywords/location — no retry."""
    registry = get_registry()

    tasks = [
        adapter.search(
            keywords=keywords,
            location=location,
            experience_min=job.experience_min,
            experience_max=job.experience_max,
            limit=limit,
        )
        for adapter in registry.values()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []

    raw_candidates: list[RawCandidate] = []
    for adapter_name, result in zip(registry.keys(), results):
        if isinstance(result, Exception):
            logger.warning("Adapter %s failed during live import: %s", adapter_name, result)
        else:
            raw_candidates.extend(result)

    apna_raw = await _source_from_apna_with_keywords(job, keywords, location, db)
    raw_candidates.extend(apna_raw)

    if location:
        loc_terms = location_search_terms(location)
        before = len(raw_candidates)
        raw_candidates = [
            raw for raw in raw_candidates
            if not raw.location or any(term in raw.location.lower() for term in loc_terms)
        ]
        dropped = before - len(raw_candidates)
        if dropped:
            logger.info("Live import location filter dropped %d candidates for job %d", dropped, job.id)

    entries: list[ShortlistEntry] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_candidates[:limit]:
        key = (raw.source_ref or "", (raw.email or "").lower())
        if key != ("", "") and key in seen:
            continue
        seen.add(key)
        candidate = await _upsert_candidate(raw, db)
        entry = await _import_without_score(candidate, job, db)
        entries.append(entry)

    await db.flush()
    return entries


async def source_candidates_for_job_live_import_with_retry(
    job: Job, db: AsyncSession, *, limit: int = 20, max_attempts: int = 4
) -> tuple[list[ShortlistEntry], dict]:
    """Search live portals with up to max_attempts broadening strategies.

    Returns (entries, diagnostic) so callers can surface exactly why zero
    results came back (expired token, wrong location, no keywords, etc.).
    """
    # Only ACTIVE openings get sourced (same gate as source_candidates_for_job).
    if getattr(job.status, "value", job.status) != "ACTIVE":
        logger.warning("Live-import sourcing refused: job %d (%s) is %s, not ACTIVE",
                       job.id, job.title, job.status)
        return [], {"detail": f"Job is {getattr(job.status, 'value', job.status)} — sourcing only runs for ACTIVE jobs."}

    # Apna wants just the CITY name — "Surat, Gujarat" must become "Surat".
    raw_loc = job.location or ""
    city_only = raw_loc.split(",")[0].strip() or None

    # Auto-extract Apna-friendly keywords from JD + title + skills.
    # Example: title "AI & Process Automation Engineer" + JD mentioning Python →
    # keywords = ["Ai Engineer", "Python", "Process Automation Engineer"]
    auto_keywords = jd_to_search_keywords(job.title, job.description, job.skills)
    title_raw = job.title or ""
    top_skills = (job.skills or [])[:2]

    # Safe fallbacks if extraction produced nothing.
    primary = auto_keywords[:2] or ([title_raw] if title_raw else [])
    broad = auto_keywords[:1] or top_skills or ([title_raw] if title_raw else [])
    title_words = [w for w in title_raw.split() if len(w) > 1
                   and w.lower() not in _TITLE_STOP_WORDS][:2]
    very_broad = ([" ".join(title_words)] if title_words else top_skills) or primary

    logger.info(
        "JD keyword extraction for job %d: title=%r -> keywords=%s | skills=%s | city=%s",
        job.id, title_raw, auto_keywords, top_skills, city_only,
    )

    strategies = [
        # 1) Auto-extracted keywords + city — best precision (recruiter-like query).
        {"keywords": primary,    "location": city_only, "label": f"JD keywords + city ({city_only})"},
        # 2) Top skills + city — when role phrase didn't land, try by tech stack.
        {"keywords": top_skills or primary, "location": city_only, "label": f"skills + city ({city_only})"},
        # 3) Auto-extracted keywords without location — widen geographic reach.
        {"keywords": primary,    "location": None,      "label": "JD keywords (no location)"},
        # 4) One short term, no location — last-resort widest net.
        {"keywords": very_broad, "location": None,      "label": "broad (no location)"},
    ]

    diagnostic: dict = {"attempts": 0, "strategies_tried": [], "detail": ""}

    for attempt, strategy in enumerate(strategies[:max_attempts], 1):
        diagnostic["attempts"] = attempt
        diagnostic["strategies_tried"].append(strategy["label"])

        logger.info(
            "Sourcing attempt %d/%d for job %d — strategy: %s | keywords: %s | location: %s",
            attempt, max_attempts, job.id, strategy["label"], strategy["keywords"][:3], strategy["location"],
        )

        try:
            entries = await _live_import_single_pass(
                job=job, db=db,
                keywords=strategy["keywords"],
                location=strategy["location"],
                limit=limit,
            )
        except Exception as exc:
            logger.warning("Sourcing attempt %d failed for job %d: %s", attempt, job.id, exc)
            diagnostic["detail"] = f"Attempt {attempt} error: {exc}"
            continue

        if entries:
            logger.info(
                "Sourcing attempt %d succeeded: %d candidates for job %d (strategy: %s)",
                attempt, len(entries), job.id, strategy["label"],
            )
            diagnostic["detail"] = f"Found {len(entries)} candidates on attempt {attempt} ({strategy['label']})"
            return entries, diagnostic

        logger.info("Attempt %d: 0 candidates for job %d — trying broader strategy", attempt, job.id)

    diagnostic["detail"] = (
        f"Tried {diagnostic['attempts']} strategies ({'; '.join(diagnostic['strategies_tried'])}), "
        "all returned 0. Check that your Apna token is saved and not expired on the Import page."
    )
    return [], diagnostic


async def _source_from_apna(job: Job, keywords: list[str], db: AsyncSession) -> list[RawCandidate]:
    """Shim: use explicit keywords with job's own location."""
    return await _source_from_apna_with_keywords(job, keywords, job.location, db)


# ── Mixed portal sourcing (Apna + Naukri in parallel) ────────────────────────

async def _naukri_search_safe(
    keywords: list[str],
    location: str | None,
    experience_min: float | None,
    experience_max: float | None,
    limit: int,
) -> list[RawCandidate]:
    """Search Naukri Resdex using server-stored cookies. Returns [] if cookies
    are missing or the search fails — never raises."""
    from app.config import get_settings
    from app.adapters.naukri_resdex import NaukriResdexAdapter
    settings = get_settings()
    cookies = settings.naukri_resdex_cookies
    if not cookies or "UNPC=" not in cookies:
        logger.info("Mixed sourcing: no Naukri cookies on server — skipping Naukri")
        return []
    try:
        adapter = NaukriResdexAdapter(cookies)
        return await adapter.search(
            keywords=keywords,
            location=location,
            experience_min=experience_min,
            experience_max=experience_max,
            limit=limit,
        )
    except Exception as exc:
        logger.warning("Mixed sourcing: Naukri search failed: %s", exc)
        return []


async def source_candidates_mixed_portals(
    job: Job,
    db: AsyncSession,
    *,
    apna_limit: int = 10,
    naukri_limit: int = 10,
) -> tuple[list[ShortlistEntry], dict]:
    """Source candidates from BOTH Apna Hire and Naukri Resdex in parallel,
    then auto-fetch phone/email for every Naukri candidate before saving.

    Flow:
      1. Apna search + Naukri search run concurrently
      2. For every Naukri result, call get_contact() to unlock phone + email
      3. Combine, deduplicate, location-filter, upsert, shortlist
    Existing sourcing code is NOT changed — this is a new independent function.
    """
    from app.config import get_settings
    from app.adapters.naukri_resdex import NaukriResdexAdapter

    settings = get_settings()

    raw_loc = job.location or ""
    city_only = raw_loc.split(",")[0].strip() or None

    auto_keywords = jd_to_search_keywords(job.title, job.description, job.skills)
    title_raw = job.title or ""
    primary = auto_keywords[:2] or ([title_raw] if title_raw else [])

    logger.info(
        "Mixed sourcing for job %d: keywords=%s location=%s apna=%d naukri=%d",
        job.id, primary, city_only, apna_limit, naukri_limit,
    )

    # ── Step 1: Run Apna and Naukri searches concurrently ─────────────────────
    naukri_cookies = settings.naukri_resdex_cookies or ""
    naukri_adapter: "NaukriResdexAdapter | None" = None

    async def _naukri_search() -> list[RawCandidate]:
        nonlocal naukri_adapter
        if not naukri_cookies or "UNPC=" not in naukri_cookies:
            logger.info("Mixed sourcing: no Naukri cookies — skipping Naukri")
            return []
        naukri_adapter = NaukriResdexAdapter(naukri_cookies)
        try:
            return await naukri_adapter.search(
                keywords=primary,
                location=city_only,
                experience_min=job.experience_min,
                experience_max=job.experience_max,
                limit=naukri_limit,
            )
        except RuntimeError as exc:
            if "captcha" not in str(exc):
                raise
            # Fall back to browser relay
            from app.api.sourcing import _queue_browser_search_and_wait
            logger.info("Mixed sourcing: INVALID_DEVICE/CAPTCHA, routing via extension relay (kw=%s loc=%s)", primary, city_only)
            result = await _queue_browser_search_and_wait(
                keywords=primary,
                location=city_only,
                experience_min=job.experience_min,
                experience_max=job.experience_max,
                limit=naukri_limit,
                timeout=65.0,  # 18s session refresh wait + retry + contact fetches
            )
            relay_err = result.get("error")
            if relay_err:
                logger.warning("Naukri relay error from extension: %s", relay_err)
                raise RuntimeError(f"naukri_relay_error: {relay_err}")
            tuples = result.get("tuples") or []
            raw_list = [naukri_adapter._to_raw(t) for t in tuples]
            # Extension pre-fetches contacts from Chrome (_phone/_email added to tuples)
            for raw, t in zip(raw_list, tuples):
                if t.get("_phone"):
                    raw.phone    = t["_phone"]
                    raw.whatsapp = t["_phone"]
                if t.get("_email"):
                    raw.email = t["_email"]
            logger.info(
                "Mixed sourcing relay: %d candidates, %d with phone from extension",
                len(raw_list), sum(1 for r in raw_list if r.phone),
            )
            return raw_list

    apna_result, naukri_result = await asyncio.gather(
        _source_from_apna_with_keywords(job, primary, city_only, db),
        _naukri_search(),
        return_exceptions=True,
    )

    naukri_error: str | None = None

    if isinstance(apna_result, Exception):
        logger.warning("Mixed sourcing: Apna error for job %d: %s", job.id, apna_result)
        apna_result = []
    if isinstance(naukri_result, Exception):
        exc = naukri_result
        if "captcha" in str(exc).lower():
            naukri_error = "captcha_required"
            logger.warning(
                "Mixed sourcing: Naukri CAPTCHA required for job %d — "
                "open resdex.naukri.com in browser, do a manual search, then refresh cookies",
                job.id,
            )
        else:
            naukri_error = str(exc)
            logger.warning("Mixed sourcing: Naukri error for job %d: %s", job.id, exc)
        naukri_result = []

    apna_raw:   list[RawCandidate] = list(apna_result)[:apna_limit]
    naukri_raw: list[RawCandidate] = list(naukri_result)[:naukri_limit]
    naukri_sid = getattr(naukri_adapter, "_last_sid", 0)

    # ── Step 2: Auto-enrich Naukri candidates with phone + email ──────────────
    naukri_contacts_fetched = 0
    if naukri_adapter and naukri_raw:
        # Count candidates whose phone was already fetched by the Chrome relay
        # (extension adds _phone/_email to tuples; Python can't call get_contact
        # due to INVALID_DEVICE).  No need to re-fetch for these.
        relay_phones = sum(1 for r in naukri_raw if r.phone)
        naukri_contacts_fetched += relay_phones
        if relay_phones:
            logger.info(
                "Mixed sourcing: %d/%d Naukri candidates already have phone from relay",
                relay_phones, len(naukri_raw),
            )

        needs_fetch = [r for r in naukri_raw if not r.phone]
        if needs_fetch:
            logger.info(
                "Mixed sourcing: fetching contacts for %d Naukri candidates (job %d)",
                len(needs_fetch), job.id,
            )
            for raw in needs_fetch:
                parts = (raw.source_ref or "").split(":")
                nk = parts[2] if len(parts) >= 3 else ""
                if not nk:
                    continue
                try:
                    contact = await naukri_adapter.get_contact(nk, sid=naukri_sid)
                    phone = contact.get("phone") or (
                        contact.get("phone_list") or [None]
                    )[0]
                    email = contact.get("email")
                    if phone:
                        raw.phone    = phone
                        raw.whatsapp = phone
                        naukri_contacts_fetched += 1
                    if email:
                        raw.email = email
                except Exception as exc:
                    logger.warning(
                        "Mixed sourcing: contact fetch failed for %s: %s",
                        raw.source_ref, exc,
                    )
                await asyncio.sleep(0.4)  # small pause between contact API calls

    diagnostic = {
        "apna_found":              len(apna_raw),
        "naukri_found":            len(naukri_raw),
        "naukri_contacts_fetched": naukri_contacts_fetched,
        "naukri_error":            naukri_error,
        "keywords":                primary,
        "location":                city_only,
    }

    # ── Step 3: Combine, deduplicate, upsert ─────────────────────────────────
    # Both Apna and Naukri already apply location filtering in their search
    # APIs, so a post-filter here would double-filter and silently drop
    # candidates whose profile location string doesn't match the city name.
    all_raw = apna_raw + naukri_raw

    seen: set[tuple[str, str]] = set()
    unique: list[RawCandidate] = []
    for raw in all_raw:
        key = (raw.source_ref or "", (raw.email or "").lower())
        if key != ("", "") and key in seen:
            continue
        seen.add(key)
        unique.append(raw)

    entries: list[ShortlistEntry] = []
    for raw in unique:
        candidate = await _upsert_candidate(raw, db)
        entry     = await _import_without_score(candidate, job, db)
        entries.append(entry)

    await db.flush()

    logger.info(
        "Mixed sourcing job %d: apna=%d naukri=%d contacts_fetched=%d -> %d unique -> %d entries",
        job.id, len(apna_raw), len(naukri_raw), naukri_contacts_fetched, len(unique), len(entries),
    )
    return entries, diagnostic


async def source_recent_top_candidates(
    job: Job,
    db: AsyncSession,
    *,
    pool: int = 20,
    top_n: int = 5,
    approach: bool = False,
) -> tuple[list[ShortlistEntry], dict]:
    """NEW flow (quota-safe): source RECENT (last 7 days) candidates from Naukri + Apna,
    rank each portal's pool against the JD, keep the top_n per portal, and SAVE them
    (upsert + shortlist) so they show up in Kairos. Does NOT unlock phone/email and does
    NOT approach — so it never spends Naukri contact-view quota. The picks are logged.

    The old find+contacts+approach path lives in source_candidates_mixed_portals and is
    left untouched — call that when you want to actually reach out.
    """
    from app.config import get_settings
    settings = get_settings()

    raw_loc   = job.location or ""
    city_only = raw_loc.split(",")[0].strip() or None
    auto_keywords = jd_to_search_keywords(job.title, job.description, job.skills)
    title_raw = job.title or ""
    primary   = auto_keywords[:2] or ([title_raw] if title_raw else [])

    # Build a JD skill/keyword set for lightweight relevance scoring (fast, free —
    # candidates are already keyword-filtered by the search, so this just re-ranks).
    jd_skills: set[str] = set()
    for s in (job.skills or []):
        for tok in re.split(r"[,/]", s or ""):
            tok = tok.strip().lower()
            if len(tok) >= 2:
                jd_skills.add(tok)
    jd_title_words = [w for w in (job.title or "").lower().split() if len(w) > 3]

    def score(raw: RawCandidate) -> float:
        text = " ".join([
            raw.current_role or "", " ".join(raw.skills or []), raw.raw_profile or "",
        ]).lower()
        s = float(sum(1 for sk in jd_skills if sk in text))
        s += sum(0.5 for w in jd_title_words if w in text)
        if raw.experience_years is not None and (job.experience_min or job.experience_max):
            lo = job.experience_min or 0
            hi = job.experience_max or 50
            if lo <= raw.experience_years <= hi:
                s += 1.0
        return s

    # ── Naukri: relay search, last 7 days, NO contacts ────────────────────────
    naukri_error: str | None = None
    naukri_raw: list[RawCandidate] = []
    naukri_sid = 0
    naukri_cookies = settings.naukri_resdex_cookies or ""
    if naukri_cookies and "UNPC=" in naukri_cookies:
        from app.adapters.naukri_resdex import NaukriResdexAdapter
        from app.api.sourcing import _queue_browser_search_and_wait
        adapter = NaukriResdexAdapter(naukri_cookies)
        try:
            result = await _queue_browser_search_and_wait(
                keywords=primary, location=city_only,
                experience_min=job.experience_min, experience_max=job.experience_max,
                limit=pool, timeout=120.0, active_in=[7, 15], skip_contacts=True,
            )
            if result.get("error"):
                naukri_error = result["error"]
            else:
                naukri_sid = result.get("sid") or 0
                naukri_raw = [adapter._to_raw(t) for t in (result.get("tuples") or [])]
        except TimeoutError:
            naukri_error = "relay_not_running"
            logger.warning("Recent-source: Naukri relay not running for job %d", job.id)
        except Exception as exc:
            naukri_error = str(exc)[:150]
            logger.warning("Recent-source: Naukri error for job %d: %s", job.id, exc)

    # ── Apna: recent candidates, NO contact unlock (unless approach=True) ──────
    apna_raw: list[RawCandidate] = []
    try:
        apna_raw = await _source_from_apna_with_keywords(
            job, primary, city_only, db, unlock_contacts=approach,
        )
    except Exception as exc:
        logger.warning("Recent-source: Apna error for job %d: %s", job.id, exc)

    # ── Rank + take top_n per portal ──────────────────────────────────────────
    naukri_top = sorted(naukri_raw, key=score, reverse=True)[:top_n]
    apna_top   = sorted(apna_raw,   key=score, reverse=True)[:top_n]

    logger.info("Recent top picks for job %d (last 7 & 15 days merged, no contacts fetched):", job.id)
    for label, picks in (("Naukri", naukri_top), ("Apna", apna_top)):
        for i, r in enumerate(picks, 1):
            logger.info(
                "  [%s #%d] %s | %s | skills=%s | score=%.1f",
                label, i, r.name, r.current_role or "-",
                ",".join((r.skills or [])[:6]), score(r),
            )

    # ── Optional: unlock contacts for JUST the top picks (approach mode) ───────
    # Apna top picks already carry unlocked phone/email from the search step. Only
    # Naukri top picks need a contact unlock — done via the relay (one view each,
    # so at most top_n Naukri views spent, not the whole pool).
    naukri_contacts_fetched = 0
    if approach and naukri_top:
        from app.api.sourcing import _queue_contact_and_wait
        for raw in naukri_top:
            parts = (raw.source_ref or "").split(":")
            nk = parts[2] if len(parts) >= 3 else ""
            if not nk:
                continue
            try:
                r = await _queue_contact_and_wait(nk, naukri_sid)
                if r.get("error"):
                    logger.warning("Recent-source contact unlock failed for %s: %s", raw.name, r["error"])
                    continue
                if r.get("phone"):
                    raw.phone = r["phone"]
                    raw.whatsapp = r["phone"]
                    naukri_contacts_fetched += 1
                if r.get("email"):
                    raw.email = r["email"]
            except Exception as exc:
                logger.warning("Recent-source contact unlock error for %s: %s", raw.name, exc)

    # ── Save picks (upsert + shortlist) so they're visible in Kairos ───────────
    entries: list[ShortlistEntry] = []
    seen: set[tuple[str, str]] = set()
    for raw in naukri_top + apna_top:
        key = (raw.source_ref or "", (raw.email or "").lower())
        if key != ("", "") and key in seen:
            continue
        seen.add(key)
        candidate = await _upsert_candidate(raw, db)
        entry     = await _import_without_score(candidate, job, db)
        entries.append(entry)
    await db.flush()

    # ── Optional: approach the reachable top picks ─────────────────────────────
    approached = 0
    approach_result: dict = {}
    if approach and entries:
        from app.services.auto_outreach import contact_job_entries, decide_primary_channel
        from app.config import get_settings as _gs
        try:
            channel, _ = await decide_primary_channel(db)
            approach_result = await contact_job_entries(
                db, job, entries, channel=channel,
                require_active_job=False, require_phone=True,
                limit=_gs().max_outreach_per_run,
            )
            approached = approach_result.get("contacted", 0)
        except Exception as exc:
            logger.error("Recent-source approach failed for job %d: %s", job.id, exc)
            approach_result = {"error": str(exc)[:200]}

    diagnostic = {
        "apna_found":    len(apna_raw),
        "naukri_found":  len(naukri_raw),
        "apna_top":      len(apna_top),
        "naukri_top":    len(naukri_top),
        "naukri_error":  naukri_error,
        "keywords":      primary,
        "location":      city_only,
        "active_in_days": [7, 15],
        "contacts_fetched": naukri_contacts_fetched,
        "approached":    approached,
        "approach_diagnostic": approach_result,
    }
    logger.info(
        "Recent-source job %d: naukri=%d apna=%d -> top naukri=%d apna=%d -> %d saved, "
        "%d naukri-contacts, %d approached",
        job.id, len(naukri_raw), len(apna_raw), len(naukri_top), len(apna_top),
        len(entries), naukri_contacts_fetched, approached,
    )
    return entries, diagnostic


async def _source_from_apna_with_keywords(
    job: Job, keywords: list[str], location: str | None, db: AsyncSession,
    *, unlock_contacts: bool = True,
) -> list[RawCandidate]:
    """Run an Apna live search if a token is saved on the server.

    Defensive by design: any failure (no token, expired token, network error) is
    logged and swallowed so it can never crash a sourcing run. Returns [] on any
    problem.

    unlock_contacts=False skips the phone/email unlock (which spends Apna credits) —
    used by the recent-top flow so contacts are only unlocked on explicit demand.
    """
    from app.services.app_settings import get_setting

    try:
        token = await get_setting(db, "apna_token")
    except Exception as exc:
        logger.warning("Could not read saved Apna token: %s", exc)
        return []

    if not token:
        logger.info("No Apna token saved — skipping live search for job %d", job.id)
        return []

    from app.adapters.apna import token_is_expired
    if token_is_expired(token):
        logger.warning("Apna token is expired — re-save it on the Import page (job %d)", job.id)
        return []

    org_id = None
    try:
        org_id = await get_setting(db, "apna_org_id")
    except Exception:
        pass

    from app.adapters.apna import ApnaAdapter

    adapter = ApnaAdapter(token=token, org_id=org_id) if org_id else ApnaAdapter(token=token)
    try:
        from app.adapters.apna import (
            _extract_live, _extract_total, _live_id, _live_to_raw,
            extract_all_unlocked_contacts,
        )
        raw_data = await adapter.search_raw(
            keywords=keywords,
            location=location,
            experience_min=job.experience_min,
            experience_max=job.experience_max,
            page=1,
            size=20,
        )
        total_apna = _extract_total(raw_data)
        raw_list = _extract_live(raw_data)
        logger.info(
            "Apna raw response for job %d: total=%d extracted=%d | keywords=%s location=%s | response_keys=%s",
            job.id, total_apna, len(raw_list),
            keywords, location,
            list(raw_data.keys())[:10] if isinstance(raw_data, dict) else type(raw_data).__name__,
        )
        if not raw_list:
            logger.warning(
                "Apna returned 0 candidates for job %d. Raw response snippet: %s",
                job.id, str(raw_data)[:500],
            )
            return []

        # Extract search-session IDs required by the phone-unlock API (same shape
        # the working manual /apna-search endpoint reads from).
        _inner = raw_data.get("data", raw_data) if isinstance(raw_data, dict) else {}
        search_id = (_inner.get("searchId") or _inner.get("search_id")
                     or raw_data.get("searchId") or "")
        base_query_id = (_inner.get("baseQueryId") or _inner.get("base_query_id")
                         or raw_data.get("baseQueryId") or "")
        sub_query_id = (_inner.get("subQueryId") or _inner.get("sub_query_id")
                        or raw_data.get("subQueryId") or "")
        logger.info(
            "Apna search meta for job %d: search_id=%r base_query_id=%r sub_query_id=%r",
            job.id, search_id, base_query_id, sub_query_id,
        )

        # Build the ID list from candidates whose phone is locked.
        # Skip entirely when unlock_contacts=False (recent-top flow — save Apna credits;
        # contacts are unlocked later only on explicit demand from the UI).
        locked_pairs = []  # (apna_id, candidate_dict)
        if unlock_contacts:
            for c in raw_list:
                apna_id = _live_id(c)
                has_phone = bool(c.get("phone") or c.get("phoneNumber") or c.get("mobile"))
                if apna_id and not has_phone:
                    locked_pairs.append((apna_id, c))

        # Cap to keep credit cost predictable.
        locked_pairs = locked_pairs[:15]
        locked_ids = [aid for aid, _ in locked_pairs]

        unlocked_map: dict[str, dict] = {}
        if locked_ids:
            logger.info(
                "Apna batch-unlock for job %d: requesting %d candidate IDs in one call. IDs=%s",
                job.id, len(locked_ids), locked_ids,
            )
            try:
                unlock_data = await adapter.unlock_candidates_batch(
                    locked_ids,
                    search_id=search_id,
                    base_query_id=base_query_id,
                    sub_query_id=sub_query_id,
                )
                logger.info(
                    "Apna batch-unlock raw response (job %d) keys=%s snippet=%s",
                    job.id,
                    list(unlock_data.keys())[:10] if isinstance(unlock_data, dict) else type(unlock_data).__name__,
                    str(unlock_data)[:600],
                )
                unlocked_map = extract_all_unlocked_contacts(unlock_data)
                logger.info(
                    "Apna batch-unlock parsed %d/%d contacts (job %d). IDs with phone: %s",
                    len(unlocked_map), len(locked_ids), job.id,
                    [k for k, v in unlocked_map.items() if v.get("phone")],
                )

                # FORCE: Apna's batch endpoint only returns ONE newly-unlocked
                # candidate per call (the rest are silently dropped). For every
                # ID whose phone we still don't have, fire a single-candidate
                # unlock call. This guarantees we try to get a phone for EVERY
                # locked candidate, not just the one Apna happens to return.
                from app.adapters.apna import extract_unlocked_contact
                missing_ids = [aid for aid in locked_ids
                               if not (unlocked_map.get(aid) or {}).get("phone")]
                if missing_ids:
                    logger.info(
                        "Apna FORCE-unlock job %d: %d IDs still locked after batch — calling single-unlock per ID",
                        job.id, len(missing_ids),
                    )
                    for aid in missing_ids:
                        try:
                            single = await adapter.unlock_candidate(
                                aid, search_id=search_id,
                                base_query_id=base_query_id, sub_query_id=sub_query_id,
                            )
                            c2 = extract_unlocked_contact(single)
                            if c2.get("phone") or c2.get("email"):
                                unlocked_map[aid] = c2
                                logger.info(
                                    "Force-unlock job %d id=%s got phone=%s email=%s",
                                    job.id, aid, c2.get("phone"), c2.get("email"),
                                )
                            else:
                                logger.info(
                                    "Force-unlock job %d id=%s no phone in response: %s",
                                    job.id, aid, str(single)[:300],
                                )
                        except Exception as exc:
                            logger.warning(
                                "Force-unlock failed for %s (job %d): %s",
                                aid, job.id, exc,
                            )
                    logger.info(
                        "Apna FORCE-unlock job %d complete: %d/%d total contacts with phone",
                        job.id,
                        sum(1 for v in unlocked_map.values() if v.get("phone")),
                        len(locked_ids),
                    )
            except Exception as exc:
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                body = ""
                try:
                    body = exc.response.text[:300] if hasattr(exc, "response") else ""
                except Exception:
                    pass
                logger.error(
                    "Apna unlock call FAILED for job %d: %s (status=%s body=%s)",
                    job.id, exc, status_code, body,
                )

        # Build RawCandidate list, injecting unlocked contact info where available.
        results = []
        for c in raw_list:
            apna_id = _live_id(c)
            if apna_id and apna_id in unlocked_map:
                info = unlocked_map[apna_id]
                ph = info.get("phone")
                em = info.get("email")
                resume = info.get("resume_link")
                if ph or em or resume:
                    c = dict(c)  # don't mutate the adapter's response dict
                    if ph and not (c.get("phone") or c.get("phoneNumber") or c.get("mobile")):
                        c["phone"] = ph
                    if em and not c.get("email"):
                        c["email"] = em
                    # Carry the unlocked resume link through to the candidate.
                    if resume and not c.get("resume_url"):
                        c["resume_url"] = resume
            rc = _live_to_raw(c)
            if rc:
                results.append(rc)

        reachable = sum(1 for r in results if r.phone or r.email)
        logger.info(
            "Apna live search: %d raw -> %d parsed, %d reachable for job %d (keywords=%s, location=%s)",
            len(raw_list), len(results), reachable, job.id, keywords, location,
        )
        return results
    except Exception as exc:
        status_code = getattr(getattr(exc, "response", None), "status_code", None)
        resp_body = ""
        try:
            resp_body = exc.response.text[:300] if hasattr(exc, "response") else ""
        except Exception:
            pass
        if status_code in (401, 403):
            logger.warning(
                "Apna token rejected (401/403) for job %d — re-save it on the Import page. Body: %s",
                job.id, resp_body,
            )
        else:
            logger.error(
                "Apna live search FAILED for job %d: %s (status=%s body=%s)",
                job.id, exc, status_code, resp_body,
            )
        return []


async def _upsert_candidate(raw: RawCandidate, db: AsyncSession) -> Candidate:
    """Insert candidate if not present (match on email or source_ref).

    If a candidate already exists but is missing phone/email/whatsapp and the
    incoming raw record HAS them (e.g. we just unlocked the Apna phone), patch
    those fields onto the existing record so they become reachable. Without this,
    a previously-imported locked Apna candidate stays unreachable forever even
    after a successful unlock.
    """
    existing = None
    if raw.email:
        result = await db.execute(select(Candidate).where(Candidate.email == raw.email))
        existing = result.scalar_one_or_none()
    if existing is None and raw.source_ref:
        result = await db.execute(
            select(Candidate).where(Candidate.source_ref == raw.source_ref)
        )
        existing = result.scalar_one_or_none()

    if existing:
        # Patch newly-available contact info onto the existing record.
        patched = False
        if raw.phone and not existing.phone:
            existing.phone = raw.phone
            patched = True
        if raw.whatsapp and not existing.whatsapp:
            existing.whatsapp = raw.whatsapp
            patched = True
        # If we now have a phone but no whatsapp, mirror it.
        if existing.phone and not existing.whatsapp:
            existing.whatsapp = existing.phone
            patched = True
        if raw.email and not existing.email:
            existing.email = raw.email
            patched = True
        # Fill a newly-unlocked resume link onto an already-known candidate.
        if raw.resume_url and not existing.resume_url:
            existing.resume_url = raw.resume_url
            patched = True
        if patched:
            logger.info(
                "Patched contact info onto existing candidate %d (%s): phone=%r email=%r",
                existing.id, existing.name, existing.phone, existing.email,
            )
        return existing

    candidate = Candidate(
        name=raw.name,
        email=raw.email,
        phone=raw.phone,
        whatsapp=raw.whatsapp or raw.phone,
        skills=raw.skills,
        experience_years=raw.experience_years,
        current_salary=raw.current_salary,
        expected_salary=raw.expected_salary,
        location=raw.location,
        notice_period_days=raw.notice_period_days,
        education=raw.education,
        current_employer=raw.current_employer,
        current_role=raw.current_role,
        raw_profile=raw.raw_profile,
        resume_url=raw.resume_url,
        source=raw.source,
        source_ref=raw.source_ref,
    )
    db.add(candidate)
    await db.flush()  # assign id
    return candidate


async def _import_without_score(candidate: Candidate, job: Job, db: AsyncSession) -> ShortlistEntry:
    result = await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.job_id == job.id,
            ShortlistEntry.candidate_id == candidate.id,
        )
    )
    existing = result.scalar_one_or_none()
    breakdown = {
        "auto_import": True,
        "source": "live_portal",
        "match_type": "portal_location_title",
    }
    if existing is not None:
        existing.score = 0.0
        existing.score_breakdown = breakdown
        if existing.status not in ADVANCED_STATUSES:
            existing.status = ShortlistStatus.SHORTLISTED
        return existing

    entry = ShortlistEntry(
        job_id=job.id,
        candidate_id=candidate.id,
        score=0.0,
        score_breakdown=breakdown,
        status=ShortlistStatus.SHORTLISTED,
    )
    db.add(entry)
    await db.flush()
    return entry


async def _score_and_shortlist(
    candidate: Candidate, job: Job, db: AsyncSession
) -> ShortlistEntry | None:
    """Score a candidate against a job and create OR update a ShortlistEntry.

    There is exactly one entry per (candidate, job) — enforced by a unique
    constraint. Re-scoring an existing pair UPDATES that row (score, insights,
    and — for not-yet-advanced entries — status); it never inserts a second row.
    """
    # Find the existing entry for this (candidate, job), if any.
    result = await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.job_id == job.id,
            ShortlistEntry.candidate_id == candidate.id,
        )
    )
    existing = result.scalar_one_or_none()

    scored = score_candidate(
        candidate_skills=candidate.skills or [],
        candidate_experience=candidate.experience_years,
        candidate_expected_salary=candidate.expected_salary,
        candidate_location=candidate.location,
        candidate_role=candidate.current_role,
        job_title=job.title,
        job_skills=job.skills or [],
        job_experience_min=job.experience_min,
        job_experience_max=job.experience_max,
        job_salary_min=job.salary_min,
        job_salary_max=job.salary_max,
        job_location=job.location,
    )

    # Enhance with AI scoring if configured
    from app.services.ai_scoring import ai_score_candidate
    ai_result = await ai_score_candidate(candidate, job)
    ai_insights = {}
    if ai_result and "score" in ai_result:
        # Blend: 60% AI score (0-10 → 0-100) + 40% rule-based
        ai_score_100 = ai_result["score"] * 10
        blended = round(scored.total * 0.4 + ai_score_100 * 0.6, 2)
        scored.total = blended
        scored.decision = "AUTO_SHORTLIST" if blended >= 65 else ("MANUAL_REVIEW" if blended >= 40 else "REJECT")
        logger.info("AI-blended score for %s: %.1f (%s)", candidate.name, blended, scored.decision)
        ai_insights = {
            "ai_strengths": ai_result.get("strengths", []),
            "ai_concerns": ai_result.get("concerns", []),
            "ai_reasoning": ai_result.get("reasoning", ""),
            "ai_opener": ai_result.get("personalized_opener", ""),
        }

    status_map = {
        "AUTO_SHORTLIST": ShortlistStatus.SHORTLISTED,
        "MANUAL_REVIEW": ShortlistStatus.PENDING,
        "REJECT": ShortlistStatus.REJECTED,
    }

    breakdown = {**(scored.breakdown or {}), **ai_insights}
    new_status = status_map[scored.decision]

    if existing is not None:
        # Re-score: always refresh the score + insights, but only re-classify the
        # status when the candidate hasn't advanced past review. A CONTACTED /
        # INTERESTED / INTERVIEW_SCHEDULED / HIRED entry keeps its status (we never
        # silently move it back to PENDING/REJECTED); PENDING/SHORTLISTED ones are
        # freely re-classified.
        from app.models.shortlist import ADVANCED_STATUSES
        existing.score = scored.total
        existing.score_breakdown = breakdown
        if existing.status not in ADVANCED_STATUSES:
            existing.status = new_status
        return existing

    entry = ShortlistEntry(
        job_id=job.id,
        candidate_id=candidate.id,
        score=scored.total,
        score_breakdown=breakdown,
        status=new_status,
    )
    db.add(entry)
    return entry


async def ingest_raw_candidates(
    raw_candidates: list[RawCandidate],
    job: "Job | None",
    db: AsyncSession,
) -> list["ShortlistEntry"]:
    """Persist a list of RawCandidate records and optionally score them against a job.

    Unlike ``source_candidates_for_job``, this function does NOT enforce the
    phone+email contact gate — Naukri Resdex search results carry no contact details
    until explicitly "viewed" (costs quota).  Candidates are saved as Naukri profiles
    and can be enriched later.

    If ``job`` is None, candidates are saved without scoring; shortlist entries
    are only created when a job is provided.
    """
    entries: list[ShortlistEntry] = []
    for raw in raw_candidates:
        candidate = await _upsert_candidate(raw, db)
        if job is not None:
            entry = await _score_and_shortlist(candidate, job, db)
            if entry:
                entries.append(entry)
    await db.flush()
    return entries

