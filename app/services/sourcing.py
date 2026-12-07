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
from app.services.location_match import classify_location, LOCATION_SCORE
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
    "guest": ["guest service", "guest relations", "front office"],
    "waiter": ["server", "steward", "food server", "restaurant waiter"],
    "waitress": ["waiter", "server", "steward"],
    "steward": ["waiter", "server", "food server"],
    "ems": ["energy management", "electrical engineer", "automation engineer"],
}


# ── JD / title → Apna-style search keywords ───────────────────────────────────
# Apna's search box is best fed 1-3 SHORT noun phrases (e.g. "AI Engineer",
# "Process Automation", "Python Developer") — exactly what a recruiter types
# manually. Long descriptive titles ("AI & Process Automation Engineer") match
# poorly because Apna does substring matching on the candidate's stated role.

_JD_ROLE_PATTERNS = [
    r"\b(ems|energy management systems?|energy management system)\s+(engineer|executive|technician|specialist)\b",
    r"\b(electrical|electronics|instrumentation|maintenance|plc|scada)\s+(engineer|executive|technician|specialist)\b",
    r"\b(guest\s+(?:relationship|relations?|service)\s+(?:executive|associate|officer|manager)|front\s+office\s+executive|receptionist\s*/\s*front\s+office\s+executive|hospitality\s+executive)\b",
    r"\b(restaurant\s+waiter|room\s+service\s+waiter|front\s+waiter|waiter(?:/waitress)?|waitress|steward|food\s+server|server(?!\s+(?:engineer|administrator|admin|developer)))\b",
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
    _UPPER_ACRONYMS = {"ai", "ml", "ui", "ux", "qa", "rpa", "ca", "cfo", "hr", "ems",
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

    role_context = f"{title or ''} {description or ''}".lower()
    is_ems_electrical_role = any(
        term in role_context
        for term in (
            "ems", "energy management", "electrical", "electronics",
            "instrumentation", "plc", "scada", "bms", "hvac",
        )
    )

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
        if is_ems_electrical_role:
            # Portals often index EMS roles under adjacent electrical or
            # automation titles. Add those before generic skills, especially
            # when JD extraction produced noisy software skills.
            if re.search(r"\bems\b|energy management", title_l):
                add("Energy Management")
            if re.search(r"\belectrical\b|ems|energy management", title_l):
                add("Electrical Engineer")
            if re.search(r"\bautomation\b|plc|scada|ems|energy management", role_context):
                add("Automation Engineer")

        ai_match = re.search(
            r"\b(ai|ml|data|cloud|devops|backend|frontend|full[\s-]?stack)\b.*?\b(engineer|developer|specialist|analyst|manager|lead)\b",
            title_l,
        )
        if ai_match:
            add(f"{ai_match.group(1)} {ai_match.group(2)}")

    # 2) Top listed skills — Apna matches these directly against candidate skills
    role_context = f"{title or ''} {description or ''}".lower()
    skill_terms = list(skills or [])
    if is_ems_electrical_role:
        software_noise = {
            "python", "sql", "mysql", "postgresql", "javascript", "typescript",
            "react", "node.js", "django", "fastapi", "flask",
        }
        domain_terms = (
            "ems", "energy management", "electrical", "electronics",
            "instrumentation", "plc", "scada", "bms", "hvac", "automation",
        )
        skill_terms = [
            value for value in skill_terms
            if str(value or "").strip().lower() not in software_noise
            or any(term in str(value or "").lower() for term in domain_terms)
        ]
    if any(term in role_context for term in ("guest", "hospitality", "waiter", "steward")):
        priority_terms = ("guest", "hospitality", "customer service", "front office", "restaurant", "food")
        generic_terms = ("communication", "english", "interpersonal", "problem")

        def skill_priority(item: tuple[int, str]) -> tuple[int, int]:
            index, value = item
            lower = str(value or "").lower()
            if any(term in lower for term in priority_terms):
                return (0, index)
            if any(term in lower for term in generic_terms):
                return (2, index)
            return (1, index)

        skill_terms = [value for _, value in sorted(enumerate(skill_terms), key=skill_priority)]

    for s in skill_terms[:2]:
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
    job: Job, db: AsyncSession, keywords: list[str], location: str | None, limit: int,
    *, portals: set[str] | None = None, diagnostic: dict | None = None,
    allow_no_contact_pipeline: bool = False,
    allow_rule_review_pipeline: bool = False,
    unlock_limit: int | None = None,
) -> list[ShortlistEntry]:
    """One search pass with specific keywords/location — no retry.

    ``portals`` — restrict to these portal names (e.g. {"APNA"}). None = every
    registered portal + Apna (legacy "all live portals" behaviour). STRICT: when
    a set is given, ONLY those portals are queried — no implicit fan-out to
    Naukri/LinkedIn/etc. (fixed 2026-07-09: the "⚡ Apna" button was silently
    also hitting every registry adapter, so Naukri candidates showed up under an
    Apna-only search).
    """
    registry = get_registry()
    want = {p.upper() for p in portals} if portals else None

    selected = {
        name: adapter for name, adapter in registry.items()
        if want is None or name.upper() in want
    }
    tasks = [
        adapter.search(
            keywords=keywords,
            location=location,
            experience_min=job.experience_min,
            experience_max=job.experience_max,
            limit=limit,
        )
        for adapter in selected.values()
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True) if tasks else []

    raw_candidates: list[RawCandidate] = []
    for adapter_name, result in zip(selected.keys(), results):
        if isinstance(result, Exception):
            logger.warning("Adapter %s failed during live import: %s", adapter_name, result)
        else:
            raw_candidates.extend(result)

    # Apna lives outside the registry (DB token, not a credential in build_registry),
    # so it's queried explicitly — but only when APNA is in scope.
    if want is None or "APNA" in want:
        apna_raw = await _source_from_apna_with_keywords(
            job, keywords, location, db,
            diagnostic=diagnostic,
            search_size=limit,
            unlock_limit=unlock_limit if unlock_limit is not None else limit,
            skip_ineligible_unlocks=not allow_rule_review_pipeline,
        )
        raw_candidates.extend(apna_raw)

    if diagnostic is not None:
        diagnostic["raw_profiles_considered"] = (
            int(diagnostic.get("raw_profiles_considered") or 0) + len(raw_candidates)
        )

    # Location validation: when the job has a city, DROP candidates that classify
    # as outstation (different city/state, no relocation signal). Local / nearby /
    # willing-to-relocate / unknown-location candidates pass. Uses the shared
    # classifier so this matches the rest of the pipeline (2026-07-09) instead of
    # the old lenient substring match that let wrong-city profiles through.
    if location and job.location:
        before = len(raw_candidates)
        kept = []
        for raw in raw_candidates:
            if classify_location(raw.location, job.location, relocate_text=raw.raw_profile) == "outstation":
                continue
            kept.append(raw)
        raw_candidates = kept
        dropped = before - len(raw_candidates)
        if diagnostic is not None:
            diagnostic["skipped_location_mismatch"] = (
                int(diagnostic.get("skipped_location_mismatch") or 0) + dropped
            )
        if dropped:
            logger.info("Live import location filter dropped %d outstation candidates for job %d", dropped, job.id)

    entries: list[ShortlistEntry] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_candidates[:limit]:
        key = (raw.source_ref or "", (raw.email or "").lower())
        if key != ("", "") and key in seen:
            if diagnostic is not None:
                diagnostic["skipped_duplicate"] = int(diagnostic.get("skipped_duplicate") or 0) + 1
            continue
        seen.add(key)
        candidate_preview = _candidate_from_raw(raw)
        skip_reason = _auto_pipeline_rule_skip_reason(candidate_preview, job)
        if not skip_reason:
            from app.services.data_quality import is_reachable
            if not is_reachable(candidate_preview):
                skip_reason = "CONTACT_NOT_AVAILABLE"
        if skip_reason:
            if diagnostic is not None:
                by_reason = diagnostic.setdefault("skipped_by_reason", {})
                by_reason[skip_reason] = int(by_reason.get(skip_reason) or 0) + 1
            if skip_reason == "CONTACT_NOT_AVAILABLE" and allow_no_contact_pipeline:
                pass
            elif skip_reason in {"NOT_ELIGIBLE", "JOB_CONFIG_INCOMPLETE"} and allow_rule_review_pipeline:
                pass
            else:
                continue
        candidate = await _upsert_candidate(raw, db)
        entry = await _import_without_score(
            candidate, job, db,
            allow_no_contact_pipeline=allow_no_contact_pipeline,
            allow_rule_review_pipeline=allow_rule_review_pipeline,
        )
        if entry:
            entries.append(entry)

    await db.flush()
    return entries


async def source_candidates_for_job_live_import_with_retry(
    job: Job, db: AsyncSession, *, limit: int = 20, max_attempts: int = 4,
    portals: set[str] | None = None, broaden_location: bool = True,
    allow_no_contact_pipeline: bool = False,
    allow_rule_review_pipeline: bool = False,
    unlock_limit: int | None = None,
) -> tuple[list[ShortlistEntry], dict]:
    """Search live portals with up to max_attempts broadening strategies.

    Returns (entries, diagnostic) so callers can surface exactly why zero
    results came back (expired token, wrong location, no keywords, etc.).

    ``portals`` — restrict to these portals (e.g. {"APNA"}); None = all (legacy).
    ``broaden_location`` — when False AND the job has a city, the no-location
    fallback strategies are dropped so the search NEVER silently widens to other
    cities (Issue: a Surat job was returning candidates from unrelated cities).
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

    # Strict location: drop the no-location fallbacks so a located job never
    # widens to other cities. Only the keyword breadth still varies.
    if not broaden_location and city_only:
        strategies = [
            {"keywords": primary,               "location": city_only, "label": f"JD keywords + city ({city_only})"},
            {"keywords": top_skills or primary, "location": city_only, "label": f"skills + city ({city_only})"},
            {"keywords": broad,                 "location": city_only, "label": f"broad keywords + city ({city_only})"},
            {"keywords": very_broad,            "location": city_only, "label": f"widest keywords + city ({city_only})"},
        ]

    diagnostic: dict = {"attempts": 0, "strategies_tried": [], "detail": "", "portals": sorted(portals) if portals else "all"}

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
                portals=portals,
                diagnostic=diagnostic,
                allow_no_contact_pipeline=allow_no_contact_pipeline,
                allow_rule_review_pipeline=allow_rule_review_pipeline,
                unlock_limit=unlock_limit,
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

    skipped_by_reason = diagnostic.get("skipped_by_reason") or {}
    apna_found = int(diagnostic.get("apna_total_found") or 0)
    apna_loaded = int(diagnostic.get("apna_profiles_loaded") or 0)
    if apna_found or apna_loaded:
        reason_bits = []
        if skipped_by_reason.get("CONTACT_NOT_AVAILABLE"):
            reason_bits.append(f"{skipped_by_reason['CONTACT_NOT_AVAILABLE']} contact locked/missing")
        if skipped_by_reason.get("NOT_ELIGIBLE"):
            reason_bits.append(f"{skipped_by_reason['NOT_ELIGIBLE']} failed job rules")
        if skipped_by_reason.get("JOB_CONFIG_INCOMPLETE"):
            reason_bits.append(f"{skipped_by_reason['JOB_CONFIG_INCOMPLETE']} need HR review data")
        if diagnostic.get("skipped_location_mismatch"):
            reason_bits.append(f"{diagnostic['skipped_location_mismatch']} location mismatch")
        suffix = "; ".join(reason_bits) or "filters/contact gates removed them"
        diagnostic["detail"] = (
            f"Apna returned {apna_found or apna_loaded} profiles and loaded {apna_loaded}, "
            f"but none could be saved into this job batch: {suffix}. "
            "Use Search Apna to unlock/save selected candidates, or edit this job's filters."
        )
    else:
        diagnostic["detail"] = (
            f"Tried {diagnostic['attempts']} strategies ({'; '.join(diagnostic['strategies_tried'])}), "
            "but Apna returned 0 profiles for those searches. Try broader role terms or use Search Apna."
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
                if _auto_pipeline_rule_skip_reason(_candidate_from_raw(raw), job):
                    continue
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
    # The portals apply location filtering in their search APIs, but the Naukri
    # relay's location suggestor can silently fail (all-India results), so every
    # candidate is CLASSIFIED against the job location on save: outstation ones
    # land as PENDING with location_status=outstation (visible for review, never
    # auto-contacted) instead of being silently dropped OR silently shortlisted.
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
        if _auto_pipeline_skip_reason(_candidate_from_raw(raw), job):
            continue
        candidate = await _upsert_candidate(raw, db)
        entry     = await _import_without_score(candidate, job, db)
        if entry:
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

    _loc_cache: dict[int, str] = {}

    def loc_class(raw: RawCandidate) -> str:
        """Candidate-vs-job location class (cached per raw object)."""
        k = id(raw)
        if k not in _loc_cache:
            _loc_cache[k] = classify_location(
                raw.location, job.location, relocate_text=raw.raw_profile,
            )
        return _loc_cache[k]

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
        # Location matters: local strongly up, nearby up, outstation strongly down —
        # the portals SHOULD have location-filtered already, but the Naukri relay's
        # location suggestor can silently fail (all-India results), so we can't trust
        # that (job 9, 2026-07-07: Hyderabad/Bengaluru saved+contacted for a Surat job).
        s += LOCATION_SCORE.get(loc_class(raw), 0.0)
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
    # For an on-site job, OUTSTATION candidates never occupy top-pick slots (no
    # contact unlock, no approach). They're still saved further down — as PENDING,
    # tagged location_status=outstation — so HR can review them separately.
    def split_outstation(raws: list[RawCandidate]) -> tuple[list[RawCandidate], list[RawCandidate]]:
        ok, out = [], []
        for r in raws:
            (out if loc_class(r) == "outstation" else ok).append(r)
        return ok, out

    naukri_ok, naukri_out = split_outstation(naukri_raw)
    apna_ok, apna_out     = split_outstation(apna_raw)
    naukri_top = sorted(naukri_ok, key=score, reverse=True)[:top_n]
    apna_top   = sorted(apna_ok,   key=score, reverse=True)[:top_n]
    # Keep the best few outstation ones for the "Location Mismatch" review section.
    outstation_kept = (
        sorted(naukri_out, key=score, reverse=True)[:top_n]
        + sorted(apna_out, key=score, reverse=True)[:top_n]
    )
    if naukri_out or apna_out:
        logger.info(
            "Recent-source job %d: %d Naukri + %d Apna outstation candidates kept "
            "out of top picks (saved for review, never auto-contacted)",
            job.id, len(naukri_out), len(apna_out),
        )

    logger.info("Recent top picks for job %d (last 7 & 15 days merged, no contacts fetched):", job.id)
    for label, picks in (("Naukri", naukri_top), ("Apna", apna_top)):
        for i, r in enumerate(picks, 1):
            logger.info(
                "  [%s #%d] %s | %s | loc=%s(%s) | skills=%s | score=%.1f",
                label, i, r.name, r.current_role or "-",
                r.location or "-", loc_class(r),
                ",".join((r.skills or [])[:6]), score(r),
            )

    # ── Optional: unlock contacts for JUST the top picks (approach mode) ───────
    # Apna top picks already carry unlocked phone/email from the search step. Only
    # Naukri top picks need a contact unlock — done via the relay (one view each,
    # so at most top_n Naukri views spent, not the whole pool).
    naukri_contacts_fetched = 0
    if approach and naukri_top:
        from app.api.sourcing import _queue_contact_and_wait
        from app.services.naukri_credit import find_known_candidate, log_credit_event
        from app.models.naukri_credit_event import CreditAction, CreditOutcome
        for raw in naukri_top:
            # Contact views cost quota — spend them only on candidates we can
            # actually auto-approach (location verified local/nearby/relocate).
            if _auto_pipeline_rule_skip_reason(_candidate_from_raw(raw), job):
                continue
            if loc_class(raw) == "missing":
                continue
            parts = (raw.source_ref or "").split(":")
            nk = parts[2] if len(parts) >= 3 else ""
            if not nk:
                continue
            # Idempotency: this profile's contact may already be in the DB from
            # an earlier search — reuse it instead of spending another credit.
            known = await find_known_candidate(db, raw.source_ref)
            if known:
                raw.phone = raw.phone or known.phone or known.whatsapp
                raw.whatsapp = raw.whatsapp or known.whatsapp or known.phone
                raw.email = raw.email or known.email
                if raw.phone:
                    naukri_contacts_fetched += 1
                await log_credit_event(db, source_ref=raw.source_ref,
                                       action_type=CreditAction.CONTACT_UNLOCK,
                                       outcome=CreditOutcome.SKIPPED_KNOWN,
                                       candidate_id=known.id, job_id=job.id,
                                       detail="reused stored contact — no credit spent")
                continue
            try:
                r = await _queue_contact_and_wait(nk, naukri_sid)
                if r.get("error"):
                    await log_credit_event(db, source_ref=raw.source_ref,
                                           action_type=CreditAction.CONTACT_UNLOCK,
                                           outcome=CreditOutcome.FAILED, job_id=job.id,
                                           detail=str(r["error"])[:400])
                    logger.warning("Recent-source contact unlock failed for %s: %s", raw.name, r["error"])
                    continue
                if r.get("phone"):
                    raw.phone = r["phone"]
                    raw.whatsapp = r["phone"]
                    naukri_contacts_fetched += 1
                if r.get("email"):
                    raw.email = r["email"]
                await log_credit_event(db, source_ref=raw.source_ref,
                                       action_type=CreditAction.CONTACT_UNLOCK,
                                       outcome=(CreditOutcome.UNLOCKED if (r.get("phone") or r.get("email"))
                                                else CreditOutcome.NO_CONTACT),
                                       job_id=job.id)
            except Exception as exc:
                await log_credit_event(db, source_ref=raw.source_ref,
                                       action_type=CreditAction.CONTACT_UNLOCK,
                                       outcome=CreditOutcome.TIMEOUT, job_id=job.id,
                                       detail=str(exc)[:400])
                logger.warning("Recent-source contact unlock error for %s: %s", raw.name, exc)

    # ── Save picks (upsert + shortlist) so they're visible in Kairos ───────────
    entries: list[ShortlistEntry] = []
    outstation_entries: list[ShortlistEntry] = []
    seen: set[tuple[str, str]] = set()
    for raw in naukri_top + apna_top + outstation_kept:
        key = (raw.source_ref or "", (raw.email or "").lower())
        if key != ("", "") and key in seen:
            continue
        seen.add(key)
        if _auto_pipeline_skip_reason(_candidate_from_raw(raw), job):
            continue
        candidate = await _upsert_candidate(raw, db)
        entry     = await _import_without_score(candidate, job, db,
                                                location_status=loc_class(raw))
        if entry is None:
            continue
        # Outstation entries are saved for the review section but are NOT part of
        # the approach list below.
        (outstation_entries if loc_class(raw) == "outstation" else entries).append(entry)
    await db.flush()

    # ── Optional: approach the reachable top picks ─────────────────────────────
    approached = 0
    approach_result: dict = {}
    if approach and entries:
        from app.models.outreach import OutreachChannel
        from app.services.auto_outreach import contact_job_entries, _ALL_OPEN_STATUSES
        from app.config import get_settings as _gs
        try:
            approach_result = await contact_job_entries(
                db, job, entries, channel=OutreachChannel.WHATSAPP,
                statuses=_ALL_OPEN_STATUSES,
                require_active_job=True, require_phone=True,
                enforce_eligibility=False,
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
        "outstation_found": len(naukri_out) + len(apna_out),
        "outstation_saved_for_review": len(outstation_entries),
    }
    logger.info(
        "Recent-source job %d: naukri=%d apna=%d -> top naukri=%d apna=%d -> %d saved "
        "(+%d outstation for review), %d naukri-contacts, %d approached",
        job.id, len(naukri_raw), len(apna_raw), len(naukri_top), len(apna_top),
        len(entries), len(outstation_entries), naukri_contacts_fetched, approached,
    )
    return entries + outstation_entries, diagnostic


async def preview_grouped_candidates(
    job: Job,
    db: AsyncSession,
    *,
    portals: set[str],
    per_portal: int = 5,
) -> dict:
    """STRICT, GROUPED, READ-ONLY multi-portal preview.

    Searches ONLY the portals in ``portals`` (e.g. {"APNA"} or {"APNA","NAUKRI"}),
    ranks each portal's pool against the JD, drops candidates that fail location
    validation (classify_location == 'outstation'), and returns up to ``per_portal``
    candidates PER PORTAL as separate groups — never merged, never cross-filled.

    Persists NOTHING and sends NO outreach (safe to call for a live preview). Contacts
    that the portal already returned are surfaced; Naukri contacts that need a paid
    unlock are left for an explicit per-row action (quota-safe), flagged accordingly.

    Returns:
        {
          "groups": {"APNA": [cand, ...], "NAUKRI": [cand, ...]},   # only requested portals
          "diagnostic": {...},
        }
    """
    from app.config import get_settings
    settings = get_settings()

    want = {p.upper() for p in portals}
    raw_loc = job.location or ""
    city_only = raw_loc.split(",")[0].strip() or None
    auto_keywords = jd_to_search_keywords(job.title, job.description, job.skills)
    title_raw = job.title or ""
    primary = auto_keywords[:2] or ([title_raw] if title_raw else [])

    jd_skills: set[str] = set()
    for s in (job.skills or []):
        for tok in re.split(r"[,/]", s or ""):
            tok = tok.strip().lower()
            if len(tok) >= 2:
                jd_skills.add(tok)
    jd_title_words = [w for w in (job.title or "").lower().split() if len(w) > 3]

    def loc_class(raw: RawCandidate) -> str:
        return classify_location(raw.location, job.location, relocate_text=raw.raw_profile)

    def score(raw: RawCandidate) -> float:
        text = " ".join([raw.current_role or "", " ".join(raw.skills or []), raw.raw_profile or ""]).lower()
        s = float(sum(1 for sk in jd_skills if sk in text))
        s += sum(0.5 for w in jd_title_words if w in text)
        if raw.experience_years is not None and (job.experience_min or job.experience_max):
            lo, hi = (job.experience_min or 0), (job.experience_max or 50)
            if lo <= raw.experience_years <= hi:
                s += 1.0
        s += LOCATION_SCORE.get(loc_class(raw), 0.0)
        return s

    def match_reason(raw: RawCandidate) -> str:
        bits = []
        lc = loc_class(raw)
        bits.append({
            "local": f"Located in {job.location}",
            "nearby": f"Near {city_only or job.location}",
            "relocate": "Open to relocating",
            "any": "Location not restricted for this job",
            "missing": "Location filtered by portal (city not stated on profile)",
        }.get(lc, lc))
        text = " ".join([raw.current_role or "", " ".join(raw.skills or [])]).lower()
        hit = [sk for sk in jd_skills if sk in text][:4]
        if hit:
            bits.append("skills: " + ", ".join(hit))
        if raw.experience_years is not None and (job.experience_min or job.experience_max):
            lo, hi = (job.experience_min or 0), (job.experience_max or 50)
            if lo <= raw.experience_years <= hi:
                bits.append(f"{raw.experience_years}y exp fits {lo:g}–{hi:g}y")
        return " · ".join(bits)

    def to_dict(raw: RawCandidate, portal: str) -> dict:
        parts = (raw.source_ref or "").split(":")
        needs_unlock = portal == "NAUKRI" and not (raw.phone or raw.email)
        return {
            "name": raw.name,
            "location": raw.location,
            "location_status": loc_class(raw),
            "experience_years": raw.experience_years,
            "current_role": raw.current_role,
            "current_employer": raw.current_employer,
            "skills": raw.skills or [],
            "expected_salary": raw.expected_salary,
            "phone": raw.phone or raw.whatsapp or None,
            "email": raw.email or None,
            "source": portal,
            "profile_url": raw.resume_url or None,
            "source_ref": raw.source_ref,
            "match_reason": match_reason(raw),
            "needs_contact_unlock": needs_unlock,
            "score": round(score(raw), 1),
        }

    def rank_group(raws: list[RawCandidate], portal: str) -> list[dict]:
        # Location validation: reject outstation. local/nearby/relocate/missing pass
        # (missing only survives because the portals filter by city server-side).
        valid = [r for r in raws if loc_class(r) != "outstation"]
        top = sorted(valid, key=score, reverse=True)[:per_portal]
        return [to_dict(r, portal) for r in top]

    groups: dict[str, list[dict]] = {}
    diagnostic: dict = {"portals": sorted(want), "location": city_only, "keywords": primary,
                        "per_portal": per_portal, "errors": {}}

    # ── Apna ──────────────────────────────────────────────────────────────────
    if "APNA" in want:
        try:
            apna_raw = await _source_from_apna_with_keywords(
                job, primary, city_only, db, unlock_contacts=False,
            )
            groups["APNA"] = rank_group(apna_raw, "APNA")
            diagnostic["apna_found"] = len(apna_raw)
        except Exception as exc:
            groups["APNA"] = []
            diagnostic["errors"]["APNA"] = str(exc)[:150]
            logger.warning("Grouped preview: Apna error for job %d: %s", job.id, exc)

    # ── Naukri (relay, recent, no paid contact unlock) ──────────────────────────
    if "NAUKRI" in want:
        naukri_cookies = settings.naukri_resdex_cookies or ""
        if not (naukri_cookies and "UNPC=" in naukri_cookies):
            groups["NAUKRI"] = []
            diagnostic["errors"]["NAUKRI"] = "no_naukri_cookies"
        else:
            try:
                from app.adapters.naukri_resdex import NaukriResdexAdapter
                from app.api.sourcing import _queue_browser_search_and_wait
                adapter = NaukriResdexAdapter(naukri_cookies)
                result = await _queue_browser_search_and_wait(
                    keywords=primary, location=city_only,
                    experience_min=job.experience_min, experience_max=job.experience_max,
                    limit=20, timeout=120.0, active_in=[7, 15], skip_contacts=True,
                )
                if result.get("error"):
                    groups["NAUKRI"] = []
                    diagnostic["errors"]["NAUKRI"] = result["error"]
                else:
                    naukri_raw = [adapter._to_raw(t) for t in (result.get("tuples") or [])]
                    groups["NAUKRI"] = rank_group(naukri_raw, "NAUKRI")
                    diagnostic["naukri_found"] = len(naukri_raw)
            except TimeoutError:
                groups["NAUKRI"] = []
                diagnostic["errors"]["NAUKRI"] = "relay_not_running"
            except Exception as exc:
                groups["NAUKRI"] = []
                diagnostic["errors"]["NAUKRI"] = str(exc)[:150]
                logger.warning("Grouped preview: Naukri error for job %d: %s", job.id, exc)

    logger.info(
        "Grouped preview job %d portals=%s -> %s",
        job.id, sorted(want), {k: len(v) for k, v in groups.items()},
    )
    return {"groups": groups, "diagnostic": diagnostic}


async def _source_from_apna_with_keywords(
    job: Job, keywords: list[str], location: str | None, db: AsyncSession,
    *, unlock_contacts: bool = True, diagnostic: dict | None = None,
    search_size: int = 20,
    unlock_limit: int = 10,
    skip_ineligible_unlocks: bool = True,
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
            size=max(1, min(int(search_size or 10), 10)),
        )
        total_apna = _extract_total(raw_data)
        raw_list = _extract_live(raw_data)
        if diagnostic is not None:
            diagnostic["apna_total_found"] = (
                int(diagnostic.get("apna_total_found") or 0) + int(total_apna or 0)
            )
            diagnostic["apna_profiles_loaded"] = (
                int(diagnostic.get("apna_profiles_loaded") or 0) + len(raw_list)
            )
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
                rc = _live_to_raw(c)
                if (skip_ineligible_unlocks
                        and rc
                        and _auto_pipeline_rule_skip_reason(_candidate_from_raw(rc), job)):
                    continue
                apna_id = _live_id(c)
                has_phone = bool(c.get("phone") or c.get("phoneNumber") or c.get("mobile"))
                if apna_id and not has_phone:
                    locked_pairs.append((apna_id, c))

        # Cap to keep credit cost predictable.
        locked_pairs = locked_pairs[:max(0, min(int(unlock_limit or 10), 10))]
        locked_ids = [aid for aid, _ in locked_pairs]

        # Credit protection: reuse contacts we already hold, stay inside today's
        # budget, and audit every decision (mirrors the Naukri credit rules).
        from app.config import get_settings as _get_settings
        from app.services.apna_credit import log_apna_unlock, plan_unlocks
        wanted_ids = locked_ids
        locked_ids, known_contacts = await plan_unlocks(
            db, wanted_ids, daily_budget=_get_settings().apna_daily_unlock_budget)
        for aid in wanted_ids:
            if aid in known_contacts:
                await log_apna_unlock(db, aid, "SKIPPED_KNOWN", job_id=job.id)
            elif aid not in locked_ids:
                await log_apna_unlock(db, aid, "SKIPPED_BUDGET", job_id=job.id)
        unlock_call_failed = False

        unlocked_map: dict[str, dict] = dict(known_contacts)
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
                                    job.id, aid, bool(c2.get("phone")), bool(c2.get("email")),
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
                unlock_call_failed = True

            for aid in locked_ids:
                got = unlocked_map.get(aid) or {}
                if got.get("phone") or got.get("email"):
                    outcome = "UNLOCKED"
                else:
                    outcome = "FAILED" if unlock_call_failed else "NO_CONTACT"
                await log_apna_unlock(db, aid, outcome, job_id=job.id)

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
        if diagnostic is not None:
            diagnostic["apna_profiles_parsed"] = (
                int(diagnostic.get("apna_profiles_parsed") or 0) + len(results)
            )
            diagnostic["apna_profiles_reachable"] = (
                int(diagnostic.get("apna_profiles_reachable") or 0) + reachable
            )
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
        # Fill a BLANK designation from the portal (never overwrite anything,
        # and never touch an HR-confirmed MANUAL value).
        if raw.current_role and not existing.current_role \
                and existing.designation_source != "MANUAL":
            existing.current_role = raw.current_role
            existing.designation_source = "PORTAL"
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
        designation_source="PORTAL" if raw.current_role else None,
    )
    db.add(candidate)
    await db.flush()  # assign id
    return candidate


def _candidate_from_raw(raw: RawCandidate) -> Candidate:
    return Candidate(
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
        designation_source="PORTAL" if raw.current_role else None,
    )


def _auto_pipeline_skip_reason(candidate: Candidate, job: Job) -> str | None:
    """Reject paid-source candidates before they pollute a job pipeline.

    Portal sourcing is operational, not an archive: no contact means we cannot
    act, and confirmed rule failures should not become HR pipeline rows.
    Missing-but-reviewable data can still land in PENDING if the person is
    reachable.
    """
    from app.services.data_quality import is_reachable

    if not is_reachable(candidate):
        return "CONTACT_NOT_AVAILABLE"
    return _auto_pipeline_rule_skip_reason(candidate, job)


def _auto_pipeline_rule_skip_reason(candidate: Candidate, job: Job) -> str | None:
    """Skip reason based only on eligibility data visible before contact unlock."""
    from app.services.shortlist_rules import evaluate_candidate_for_job

    rules = evaluate_candidate_for_job(candidate, job)
    if rules.outcome == "NOT_ELIGIBLE":
        return "NOT_ELIGIBLE"
    if rules.outcome == "JOB_CONFIG_INCOMPLETE":
        return "JOB_CONFIG_INCOMPLETE"
    return None


async def _import_without_score(
    candidate: Candidate, job: Job, db: AsyncSession,
    *, location_status: str | None = None,
    allow_no_contact_pipeline: bool = False,
    allow_rule_review_pipeline: bool = False,
) -> ShortlistEntry | None:
    if location_status is None:
        location_status = classify_location(
            candidate.location, job.location, relocate_text=candidate.raw_profile,
        )
    breakdown = {
        "auto_import": True,
        "source": "live_portal",
        "match_type": "portal_location_title",
        "location_status": location_status,
    }
    # Deterministic rules decide the landing status — an unevaluated import can
    # no longer become SHORTLISTED on location alone (KEYUR PATIL incident,
    # 2026-07-10: over-budget candidate auto-shortlisted + auto-messaged).
    # Anything short of a full SHORTLIST lands PENDING for HR review; reasons
    # (incl. NOT_ELIGIBLE evidence and the old outstation case) are stored in
    # the breakdown. Import never auto-REJECTs — that stays with the scored
    # flow and HR.
    from app.services.shortlist_rules import evaluate_candidate_for_job
    rules = evaluate_candidate_for_job(candidate, job)
    skip_reason = _auto_pipeline_skip_reason(candidate, job)
    if skip_reason:
        if skip_reason == "CONTACT_NOT_AVAILABLE" and allow_no_contact_pipeline:
            breakdown["contact_gate"] = {
                "reason": "CONTACT_NOT_AVAILABLE",
                "message": "Contact details are locked or missing; keep for HR review, but do not send outreach.",
            }
        elif skip_reason in {"NOT_ELIGIBLE", "JOB_CONFIG_INCOMPLETE"} and allow_rule_review_pipeline:
            breakdown["rules_review_gate"] = {
                "reason": skip_reason,
                "message": "Saved for HR review from Apna; do not auto-approach unless HR confirms fit.",
            }
        else:
            logger.info(
                "Live import skipped candidate %s for job %d: %s",
                candidate.name, job.id, skip_reason,
            )
            return None
    breakdown["rules"] = rules.as_dict()
    import_status = (
        ShortlistStatus.SHORTLISTED if rules.outcome == "SHORTLIST" and not skip_reason
        else ShortlistStatus.PENDING
    )
    result = await db.execute(
        select(ShortlistEntry).where(
            ShortlistEntry.job_id == job.id,
            ShortlistEntry.candidate_id == candidate.id,
        )
    )
    existing = result.scalar_one_or_none()
    if existing is not None:
        existing.score = 0.0
        existing.score_breakdown = breakdown
        if existing.status not in ADVANCED_STATUSES:
            existing.status = import_status
        if existing.relationship_type is None:
            existing.relationship_type = "SOURCED"
        return existing

    entry = ShortlistEntry(
        job_id=job.id,
        candidate_id=candidate.id,
        score=0.0,
        score_breakdown=breakdown,
        status=import_status,
        relationship_type="SOURCED",
    )
    db.add(entry)
    await db.flush()
    return entry


def _ai_score_to_100(raw) -> float | None:
    """The model's 0-10 score as 0-100, clamped; None when it is not a usable number.

    The model's output is untrusted: "high", null or 15 must fall back to the
    rule score rather than crash the run or push the blend past 100.
    """
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    return max(0.0, min(10.0, value)) * 10


async def _score_and_shortlist(
    candidate: Candidate, job: Job, db: AsyncSession,
    relationship_type: str = "SOURCED",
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
    ai_score_100 = _ai_score_to_100(ai_result.get("score")) if isinstance(ai_result, dict) else None
    if ai_score_100 is not None:
        # Blend: 60% AI score (0-10 → 0-100) + 40% rule-based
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
    breakdown["location_status"] = classify_location(
        candidate.location, job.location, relocate_text=candidate.raw_profile,
    )

    # Deterministic rule gates (location+salary mandatory, then relevance).
    # DEMOTE-ONLY: the AI-blended score can never promote a candidate past a
    # failed or unconfirmed gate; it still ranks candidates who pass.
    from app.services.shortlist_rules import evaluate_candidate_for_job
    rules = evaluate_candidate_for_job(candidate, job)
    breakdown["rules"] = rules.as_dict()
    if rules.outcome == "NOT_ELIGIBLE":
        scored.decision = "REJECT"
    elif rules.outcome in ("NEEDS_REVIEW", "JOB_CONFIG_INCOMPLETE") \
            and scored.decision == "AUTO_SHORTLIST":
        scored.decision = "MANUAL_REVIEW"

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
        if existing.relationship_type is None:
            existing.relationship_type = relationship_type
        return existing

    entry = ShortlistEntry(
        job_id=job.id,
        candidate_id=candidate.id,
        score=scored.total,
        score_breakdown=breakdown,
        status=new_status,
        relationship_type=relationship_type,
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

