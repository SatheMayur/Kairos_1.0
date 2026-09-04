"""Apna (apnaHire) CSV adapter — parses an Apna employer applicant export.

Apna export layouts vary, so columns are matched by header name with broad
aliases. If Apna gives you an Excel file, open it and "Save As → CSV" first.

Not a live API adapter (Apna has no public employer API) — feed the CSV via the
import endpoint, exactly like Naukri/WorkIndia.
"""
from __future__ import annotations

import csv
import io
import logging
import re

from app.adapters.base import BasePortalAdapter, RawCandidate
from app.adapters.naukri import _find_col, _parse_salary, _parse_experience, _parse_notice
from app.models.candidate import CandidateSource
from app.utils.phone import normalize_indian_mobile

logger = logging.getLogger(__name__)

# Apna uses the literal string "Not Available" as a null placeholder in many columns.
_NA = {"not available", "na", "n/a", ""}


def _apna_experience(value: str):
    """Apna writes experience like '6yrs 7mos' / '5yrs ' / '11yrs 1mos'."""
    if not value:
        return None
    m = re.search(r"(\d+)\s*yrs?(?:\s*(\d+)\s*mos)?", value, re.I)
    if m:
        years = int(m.group(1)) + (int(m.group(2)) / 12 if m.group(2) else 0)
        return round(years, 1)
    return _parse_experience(value)

_NAME   = {"candidate name", "name", "full name", "applicant name", "candidate"}
_EMAIL  = {"email", "email id", "email address", "e-mail"}
_PHONE  = {"mobile number", "mobile", "phone", "phone number", "contact number",
           "contact", "whatsapp number", "whatsapp", "mobile no", "mobile no."}
_EXP    = {"experience", "total experience", "work experience",
           "years of experience", "exp", "experience (years)"}
_LOC    = {"location", "city", "current location", "preferred location",
           "candidate location", "candidate city", "candidate area"}
_SKILLS = {"skills", "key skills", "skill set", "sub department"}
_ROLE   = {"job title", "designation", "current designation", "current job title",
           "applied for", "role", "current role", "job role", "current job role"}
_EMP    = {"company", "current company", "current employer", "employer"}
_CURSAL = {"current salary", "current ctc", "current ctc (monthly)"}
_EXPSAL = {"expected salary", "expected ctc", "expected salary (monthly)", "expected salary (per month)"}
_NOTICE = {"notice period", "availability", "notice"}
_EDU    = {"education", "qualification", "highest qualification", "degree"}


class ApnaCSVAdapter(BasePortalAdapter):
    """Parses an Apna employer CSV export into RawCandidate records."""

    @property
    def source(self) -> CandidateSource:
        return CandidateSource.APNA

    async def search(self, keywords, location=None,
                     experience_min=None, experience_max=None, limit=50):
        return []  # no live API — data comes via CSV import

    def parse_csv(self, csv_text: str) -> list[RawCandidate]:
        reader = csv.reader(io.StringIO(csv_text.strip()))
        rows = list(reader)
        if not rows:
            return []

        headers = [h.strip() for h in rows[0]]
        col = {
            "name":   _find_col(headers, _NAME),
            "email":  _find_col(headers, _EMAIL),
            "phone":  _find_col(headers, _PHONE),
            "exp":    _find_col(headers, _EXP),
            "loc":    _find_col(headers, _LOC),
            "skills": _find_col(headers, _SKILLS),
            "role":   _find_col(headers, _ROLE),
            "emp":    _find_col(headers, _EMP),
            "cursal": _find_col(headers, _CURSAL),
            "expsal": _find_col(headers, _EXPSAL),
            "notice": _find_col(headers, _NOTICE),
            "edu":    _find_col(headers, _EDU),
        }

        def get(row: list[str], key: str) -> str:
            i = col[key]
            if i is None or i >= len(row):
                return ""
            val = row[i].strip()
            return "" if val.lower() in _NA else val  # treat "Not Available" as empty

        out: list[RawCandidate] = []
        for row in rows[1:]:
            if not row or not any(row):
                continue
            name = get(row, "name")
            if not name:
                continue
            skills = [s.strip() for s in get(row, "skills").replace(";", ",").split(",") if s.strip()]
            phone = normalize_indian_mobile(get(row, "phone"))
            out.append(
                RawCandidate(
                    name=name,
                    source=CandidateSource.APNA,
                    email=get(row, "email") or None,
                    phone=phone,
                    whatsapp=phone,
                    skills=skills,
                    experience_years=_apna_experience(get(row, "exp")),
                    current_salary=_parse_salary(get(row, "cursal")),
                    expected_salary=_parse_salary(get(row, "expsal")),
                    notice_period_days=_parse_notice(get(row, "notice")),
                    location=get(row, "loc") or None,
                    current_employer=get(row, "emp") or None,
                    current_role=get(row, "role") or None,
                    education=get(row, "edu") or None,
                    source_ref=f"apna:{get(row, 'email') or phone or name}",
                )
            )

        logger.info("ApnaCSVAdapter: parsed %d candidates", len(out))
        return out


# ─────────────────────────────────────────────────────────────────────────────
# Live API adapter — searches Apna Hire's white-collar database in real time.
# Proxied server-side to avoid CORS.  Token = JWT from employer.apna.co
# localStorage.__token__
# ─────────────────────────────────────────────────────────────────────────────
import httpx
from typing import Optional as _Opt

APNA_SEARCH_URL = "https://production.apna.co/cerebro/api/v1/white-collar-search/ic"
APNA_UNLOCK_URL = "https://production.apna.co/cerebro/api/v1/employer-user-activity/performCreditAction/VIEW_PHONE_NUMBER"
# Employer "All Jobs" dashboard feed — the list of jobs we've POSTED on Apna
# (title, status, applicants, database matches). Paginated (page_size ≤ 10).
APNA_JOBS_URL = "https://production.apna.co/api/employer/v10/jobs/"
# Per-job applicants feed ("selectedTab=applied" on the Apna job page).
# POST {jobId,size,page,sortKey,sortOrder,filters:{tab,subTab}}. {job_id} is filled in.
APNA_APPLICATIONS_URL = "https://production.apna.co/quarter-master/api/v4/jobs/{job_id}/applications/"
# "View Number" action — mark an applicant connected; the response returns their
# phone. PUT {application_id, connection_status:"connected", connection_remark}.
APNA_CONNECTION_URL = "https://production.apna.co/api/employer/v3/update_connection_status/"


def _search_url() -> str:
    """The Apna search endpoint. Configurable (APNA_SEARCH_URL env) so the host
    can be switched — e.g. production.apna.co vs employer.apna.co — without a code
    change, since Apna has moved it before."""
    try:
        from app.config import get_settings
        return get_settings().apna_search_url or APNA_SEARCH_URL
    except Exception:
        return APNA_SEARCH_URL


def _unlock_url() -> str:
    """Apna's candidate unlock / download endpoint."""
    try:
        from app.config import get_settings
        return getattr(get_settings(), "apna_unlock_url", None) or APNA_UNLOCK_URL
    except Exception:
        return APNA_UNLOCK_URL


def _clean_token(token: str) -> str:
    """Strip stray quotes/whitespace/prefixes from a pasted token.

    People often copy the token with the surrounding quotes the console prints
    (e.g.  'eyJ...'  or  "eyJ..."), or with a leading 'Token '/'Bearer '. Any of
    those makes Apna reject it as invalid-token. Normalise to the bare JWT.
    """
    t = (token or "").strip().strip('"').strip("'").strip()
    for prefix in ("token ", "bearer "):
        if t.lower().startswith(prefix):
            t = t[len(prefix):].strip()
    return t


def token_expiry(token: str) -> _Opt[int]:
    """Return the JWT 'exp' (unix seconds) if the token can be decoded, else None.

    Apna tokens are short-lived JWTs. Reading the expiry locally lets us catch a
    stale token BEFORE making a doomed call that returns 401 invalid-token."""
    import base64
    import json
    t = _clean_token(token)
    parts = t.split(".")
    if len(parts) < 2:
        return None
    try:
        seg = parts[1] + "=" * (-len(parts[1]) % 4)
        data = json.loads(base64.urlsafe_b64decode(seg))
        exp = data.get("exp")
        return int(exp) if exp is not None else None
    except Exception:
        return None


def token_is_expired(token: str) -> bool:
    import time
    exp = token_expiry(token)
    return exp is not None and exp <= int(time.time())


def expired_token_message(token: str = "") -> str:
    """Plain-English guidance for Kirti when the Apna token is missing/expired —
    no jargon, tells her exactly what to do."""
    import time
    when = ""
    exp = token_expiry(token)
    if exp:
        import datetime
        when = f" (it expired on {datetime.datetime.utcfromtimestamp(exp).strftime('%d %b %Y')})"
    return (
        f"Your Apna login has expired{when}. Apna logins only last a short while, so this is normal.\n\n"
        "To reconnect:\n"
        "1) Open employer.apna.co in your browser and log in.\n"
        "2) Come back to this Import page and click Setup connection in the Apna section.\n"
        "3) Come back here and search again.\n\n"
        "If setup does not work, use Advanced token entry in the same Apna section."
    )


class ApnaAdapter(BasePortalAdapter):
    """Searches Apna Hire's white-collar candidate database via live API."""

    def __init__(self, token: str, org_id: str = "2012727", workspace_id: str = ""):
        self.token = _clean_token(token)
        self.org_id = org_id
        self.workspace_id = workspace_id

    @property
    def source(self) -> CandidateSource:
        return CandidateSource.APNA

    def _headers(self) -> dict:
        return {
            "Authorization": f"Token {self.token}",
            "orgId": self.org_id,
            "workspaceId": self.workspace_id,
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
        }

    def _body(self, keywords, location, experience_min, experience_max, page, size) -> dict:
        kw_entities = [
            {"label": kw, "value": kw, "type": "Title", "selected": True, "keyword": True, "mustHave": False}
            for kw in keywords
        ]
        cities = [{"label": location, "value": location}] if location else []
        exp: dict = {}
        if experience_min is not None:
            exp["minExperience"] = experience_min
        if experience_max is not None:
            exp["maxExperience"] = experience_max
        return {
            "baseQuery": {
                "mustKeywordsEntity": [], "keywordsEntity": kw_entities,
                "currentClusterCitiesV2": [], "currentClusterCities": cities,
                "states": [], "preferredStates": [], "preferredClusterCities": [],
                "requestType": "any", "daysSinceLastActivity": 180,
                "disclosedSalary": True, "preferRelocation": False, "candidate_phone_numbers": [],
            },
            "keywordsEntity": kw_entities, "mustKeywordsEntity": [], "excludeKeywords": [],
            "currentClusterCities": cities, "preferredClusterCities": [],
            "daysSinceLastActivity": 180, "industries": [], "requestType": "any",
            "page": page, "size": size, "disclosedSalary": True,
            "sortOrder": "DESC", "sortKey": "relevance",
            "customDepartments": None, "states": [], "preferredStates": [],
            "preferRelocation": False, "degreeSpecializations": [],
            "cityAreasFilter": {"cityAreas": [], "areaSphere": {"label": "5 km", "value": "5"}},
            "unlockedSince": None, "englishLevel": [], **exp,
        }

    async def search_raw(self, keywords, location=None, experience_min=None, experience_max=None, page=1, size=20) -> dict:
        body = self._body(keywords, location, experience_min, experience_max, page, size)
        # trust_env=False → connect DIRECTLY, ignoring any ambient HTTP(S)_PROXY /
        # ALL_PROXY env vars. On some hosts the server process inherits a dead
        # "block-egress" proxy (e.g. http://127.0.0.1:9) that httpx would otherwise
        # route through, making every Apna call fail with "All connection attempts
        # failed" even though the network is fine.
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            resp = await client.post(_search_url(), json=body, headers=self._headers())
            resp.raise_for_status()
            return resp.json()

    async def search(self, keywords, location=None, experience_min=None, experience_max=None, limit=20, page=1) -> list[RawCandidate]:
        data = await self.search_raw(keywords, location, experience_min, experience_max, page, limit)
        return [rc for rc in (_live_to_raw(c) for c in _extract_live(data)) if rc]

    async def unlock_candidate(self, candidate_id: str,
                               search_id: str = "", base_query_id: str = "",
                               sub_query_id: str = "") -> dict:
        """Unlock a candidate's phone number via Apna's VIEW_PHONE_NUMBER credit action."""
        body = {
            "candidate_ids": [candidate_id],
            "enterprise_member_id": "",
            "workspace_id": self.workspace_id or "",
            "search_id": search_id,
            "base_query_id": base_query_id,
            "sub_query_id": sub_query_id,
            "job_id": "",
            "route": "cerebro",
        }
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            resp = await client.post(_unlock_url(), json=body, headers=self._headers())
            resp.raise_for_status()
            data = resp.json()
            logger.info("Apna unlock succeeded for candidate %s", candidate_id)
            return data

    async def unlock_candidates_batch(self, candidate_ids: list[str],
                                      search_id: str = "", base_query_id: str = "",
                                      sub_query_id: str = "") -> dict:
        """Unlock MANY candidates' phone numbers in a single Apna API call.

        Apna's VIEW_PHONE_NUMBER endpoint accepts a list of candidate_ids and
        returns all of their contact details in one response. This saves per-call
        latency and credit-API overhead vs. calling unlock_candidate N times.
        Returns the raw response — use extract_all_unlocked_contacts() to parse.
        """
        if not candidate_ids:
            return {}
        body = {
            "candidate_ids": list(candidate_ids),
            "enterprise_member_id": "",
            "workspace_id": self.workspace_id or "",
            "search_id": search_id,
            "base_query_id": base_query_id,
            "sub_query_id": sub_query_id,
            "job_id": "",
            "route": "cerebro",
        }
        async with httpx.AsyncClient(timeout=60, trust_env=False) as client:
            resp = await client.post(_unlock_url(), json=body, headers=self._headers())
            # Log status before raising so we can see WHY a 4xx happened.
            if resp.status_code >= 400:
                logger.error(
                    "Apna batch unlock failed: status=%d body=%s ids=%s",
                    resp.status_code, resp.text[:400], candidate_ids[:5],
                )
            resp.raise_for_status()
            data = resp.json()
            logger.info(
                "Apna batch unlock succeeded for %d candidates", len(candidate_ids),
            )
            return data

    async def list_jobs_page(self, page: int = 1, page_size: int = 10) -> dict:
        """Fetch ONE page of the employer 'All Jobs' feed (jobs we posted on Apna).

        Returns the raw Apna response: {count, next, previous, active_count,
        expired_count, under_review_count, payment_pending_count, paid_jobs_count,
        archived_count, results: [...]}.
        """
        url = _jobs_url()
        params = {"page": page, "page_size": max(1, min(int(page_size), 10))}
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            resp = await client.get(url, params=params, headers=self._headers())
            if resp.status_code >= 400:
                logger.error(
                    "Apna list_jobs failed: status=%d body=%s",
                    resp.status_code, resp.text[:400],
                )
            resp.raise_for_status()
            return resp.json()

    async def list_all_jobs(self, max_pages: int = 20) -> dict:
        """Fetch EVERY page of the posted-jobs feed and return a single merged dict.

        Loops until Apna's `next` link is null (or max_pages as a safety cap).
        Returns {summary: {...counts...}, jobs: [normalized cards]}.
        """
        first = await self.list_jobs_page(page=1)
        results = list(first.get("results") or [])
        # Walk remaining pages using the reported total count so we don't rely on
        # the (http vs https) `next` URL being reachable server-side.
        total = int(first.get("count") or 0)
        page = 2
        while len(results) < total and page <= max_pages:
            try:
                nxt = await self.list_jobs_page(page=page)
            except Exception as exc:
                logger.warning("Apna list_jobs page %d failed: %s", page, exc)
                break
            batch = nxt.get("results") or []
            if not batch:
                break
            results.extend(batch)
            page += 1

        summary = {
            "total": total or len(results),
            "active": int(first.get("active_count") or 0),
            "under_review": int(first.get("under_review_count") or 0),
            "expired": int(first.get("expired_count") or 0),
            "payment_pending": int(first.get("payment_pending_count") or 0),
            "archived": int(first.get("archived_count") or 0),
            "paid_jobs": int(first.get("paid_jobs_count") or 0),
        }
        return {"summary": summary, "jobs": [apna_job_to_card(j) for j in results]}

    async def list_applications(self, job_id, page: int = 1, size: int = 20,
                                tab: str = "allCandidates", sub_tab: str = "") -> dict:
        """Fetch ONE page of a job's applicants ('applied' tab on Apna).

        Returns {total, applicants:[normalized cards]}.
        """
        url = APNA_APPLICATIONS_URL.format(job_id=job_id)
        body = {
            "jobId": str(job_id), "size": max(1, min(int(size), 50)), "page": max(1, int(page)),
            "sortKey": None, "sortOrder": "DESC",
            "filters": {"tab": tab or "allCandidates", "subTab": sub_tab or ""},
        }
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            resp = await client.post(url, json=body, headers=self._headers())
            if resp.status_code >= 400:
                logger.error("Apna list_applications failed: status=%d body=%s",
                             resp.status_code, resp.text[:400])
            resp.raise_for_status()
            data = resp.json()
        inner = data.get("data", data) if isinstance(data, dict) else {}
        rows = inner.get("data", []) if isinstance(inner, dict) else []
        total = inner.get("count") if isinstance(inner, dict) else None
        return {
            "total": int(total) if isinstance(total, int) else len(rows),
            "applicants": [apna_applicant_to_card(a) for a in rows if isinstance(a, dict)],
        }

    async def list_all_applications(self, job_id, tab: str = "allCandidates",
                                    size: int = 20, max_pages: int = 30) -> dict:
        """Fetch EVERY page of a job's applicants so the UI can filter the full set."""
        first = await self.list_applications(job_id, page=1, size=size, tab=tab)
        applicants = list(first["applicants"])
        total = first["total"]
        page = 2
        while len(applicants) < total and page <= max_pages:
            try:
                nxt = await self.list_applications(job_id, page=page, size=size, tab=tab)
            except Exception as exc:
                logger.warning("Apna applications page %d (job %s) failed: %s", page, job_id, exc)
                break
            if not nxt["applicants"]:
                break
            applicants.extend(nxt["applicants"])
            page += 1
        return {"total": total or len(applicants), "applicants": applicants}

    async def reveal_number(self, application_id, remark: str = "desktop_call") -> dict:
        """'View Number' — mark an applicant connected; Apna returns their phone.

        These are people who APPLIED to the job, so the number is served under the
        job plan (not a database-unlock credit). Returns
        {phone, connection_status, number_shared, user_id, status}.
        """
        body = {
            "application_id": str(application_id),
            "connection_status": "connected",
            "connection_remark": remark,
            "connection_metadata": {},
        }
        async with httpx.AsyncClient(timeout=30, trust_env=False) as client:
            resp = await client.put(APNA_CONNECTION_URL, json=body, headers=self._headers())
            if resp.status_code >= 400:
                logger.error("Apna reveal_number failed: status=%d body=%s",
                             resp.status_code, resp.text[:300])
            resp.raise_for_status()
            data = resp.json() if resp.content else {}
        return {
            "phone": _s(data.get("phone") or data.get("phone_number")),
            "connection_status": _s(data.get("connection_status")),
            "number_shared": _s(data.get("number_shared")),
            "user_id": _s(data.get("user_id")),
            "status": _s(data.get("status")),
        }


def _jobs_url() -> str:
    """The employer posted-jobs endpoint (configurable via APNA_JOBS_URL env)."""
    try:
        from app.config import get_settings
        return getattr(get_settings(), "apna_jobs_url", None) or APNA_JOBS_URL
    except Exception:
        return APNA_JOBS_URL


# ── Posted-jobs (employer "All Jobs") helpers ─────────────────────────────────

# Apna job `status` code → human label. Verified from live data: 2 = Expired,
# 4 = payment pending ("Select Plan"). Others are best-effort; unknown codes fall
# back to an expiry-date check in _job_status_label().
_JOB_STATUS_LABELS = {
    1: "Active",
    2: "Expired",
    3: "Under Review",
    4: "Select Plan",
    5: "Under Review",
    6: "Archived",
}


def _job_status_label(status, expiry: _Opt[str]) -> str:
    """Map an Apna job status code to the badge text shown on the dashboard.

    Falls back to comparing the expiry date against today when the code is
    unrecognised, so a new Apna status can't leave the badge blank.
    """
    label = _JOB_STATUS_LABELS.get(status)
    if label:
        return label
    if expiry:
        try:
            import datetime
            exp = datetime.date.fromisoformat(str(expiry)[:10])
            return "Expired" if exp < datetime.date.today() else "Active"
        except Exception:
            pass
    return "Unknown"


def apna_job_to_card(j: dict) -> dict:
    """Normalise one raw Apna job into the flat shape the dashboard renders."""
    if not isinstance(j, dict):
        return {}
    hr = j.get("hr") if isinstance(j.get("hr"), dict) else {}
    created_by = j.get("created_by") if isinstance(j.get("created_by"), dict) else {}
    jd = j.get("job_data") if isinstance(j.get("job_data"), dict) else {}
    category = j.get("job_category") if isinstance(j.get("job_category"), dict) else {}
    status = j.get("status")
    expiry = _s(j.get("expiry"))
    return {
        "id": j.get("id"),
        "title": _s(j.get("title")) or "Untitled job",
        "status": status,
        "status_label": _job_status_label(status, expiry),
        "location": _s(j.get("address_representation_v2")),
        "posted_on": _s(j.get("created_on")),
        "reposted_date": _s(j.get("reposted_date")),
        "expiry": expiry,
        # Recruiter shown on the card is the job's HR contact, falling back to the
        # account that created it.
        "recruiter": _s(hr.get("full_name")) or _s(created_by.get("full_name")),
        "recruiter_phone": _s(hr.get("phone_number")),
        # "Applied to job" and "Database Matches" — the two headline counts.
        "applied_count": int(j.get("total_application") or 0),
        "review_pending": int(j.get("application_review_pending") or 0),
        "matched_count": int(j.get("matched_count") or 0),
        "category": _s(category.get("type")),
        "salary": _s(j.get("salary_representation")),
        "plan": _s((jd.get("plan") or {}).get("title")) if isinstance(jd.get("plan"), dict) else None,
        "deeplink": _s(jd.get("job_detail_deeplink")) or _s(jd.get("new_deeplink")),
    }


def apna_applicant_to_card(a: dict) -> dict:
    """Normalise one raw Apna applicant (job 'applied' tab) into a flat card."""
    if not isinstance(a, dict):
        return {}
    cur = a.get("currentExperience") if isinstance(a.get("currentExperience"), dict) else {}
    edu = a.get("education") if isinstance(a.get("education"), dict) else {}
    loc = a.get("location") if isinstance(a.get("location"), dict) else {}
    acts = a.get("employerActions") if isinstance(a.get("employerActions"), dict) else {}
    ticker = a.get("ticker") if isinstance(a.get("ticker"), dict) else {}

    # Photo: Apna gives a real CDN url OR an "initial_avatars/initialsXX" stub —
    # only pass through real URLs so the UI can fall back to initials otherwise.
    photo = _s(a.get("profilePhotoUrl"))
    if photo and not photo.startswith("http"):
        photo = None

    edu_str = None
    if edu:
        edu_str = " · ".join(x for x in [_s(edu.get("courseTitle")) or _s(edu.get("level")),
                                         _s(edu.get("educationInstitute"))] if x)

    return {
        "id": _s(a.get("userId")),
        "application_id": _s(a.get("applicationId")),
        "name": _strip(a.get("fullName")) or "Unknown",
        "photo": photo,
        "role": _strip(cur.get("jobTitle")),
        "company": _strip(cur.get("organisationTitle")),
        "experience": _s(a.get("totalExpInYears")),
        "salary": _s(a.get("salary")) or (f"₹ {a['currentSalary']:,} / mos" if isinstance(a.get("currentSalary"), (int, float)) and a["currentSalary"] else None),
        "location": _s(loc.get("displayName")) or _s(loc.get("cityName")),
        "education": edu_str,
        "notice_period": _s(a.get("noticePeriod")),
        "age": a.get("age") if isinstance(a.get("age"), int) else None,
        "gender": {"m": "Male", "f": "Female"}.get(_s(a.get("gender")), None),
        "languages": [x for x in (a.get("knownLanguages") or []) if x],
        "english": _s(a.get("englishProficiency")),
        "email": _s(a.get("email")),
        "resume_url": _s(a.get("resume")),
        "applied_at": _s(a.get("leadCreatedAt")),
        "last_active": _s(a.get("candidateLastActiveAt")),
        "hiring_state": _s(a.get("hiringState")),
        "shortlisted": bool(acts.get("shortlisted")),
        "rejected": bool(acts.get("rejected")),
        "connection_status": _s(a.get("connectionStatus")),
        # Phone is present only once the applicant has been connected/number viewed.
        "phone": _s(a.get("phone") or a.get("phoneNumber") or a.get("phone_number")),
        "number_shared": _s(a.get("numberShared") or a.get("number_shared")),
        "candidate_action": _s(a.get("candidateActions")),
        "ticker": _s(ticker.get("text")),
        # AI match analysis Apna computed for this applicant vs the job.
        "match_bucket": _s(a.get("matchBucket")),
        "match_score": a.get("compositeScore") if isinstance(a.get("compositeScore"), (int, float)) else None,
        "matching_summary": [x for x in (a.get("matchingSummary") or []) if x],
        "not_matching_summary": [x for x in (a.get("notMatchingSummary") or []) if x],
    }


# ── Live search helpers ───────────────────────────────────────────────────────

def _extract_live(data: dict) -> list[dict]:
    # Real Apna response: {statusCode, data: {users: [...], count: N}, ...}
    if isinstance(data, dict):
        inner = data.get("data", data)
        if isinstance(inner, dict):
            for key in ("users", "candidates", "results", "items", "docs"):
                if isinstance(inner.get(key), list):
                    return inner[key]
        if isinstance(inner, list):
            return inner
        for key in ("candidates", "results", "items"):
            if isinstance(data.get(key), list):
                return data[key]
    return data if isinstance(data, list) else []


def _extract_total(data: dict) -> int:
    if isinstance(data, dict):
        inner = data.get("data", data)
        if isinstance(inner, dict):
            for key in ("count", "totalCount", "total", "totalResults"):
                if isinstance(inner.get(key), int):
                    return inner[key]
        for key in ("totalCount", "total", "count", "totalResults"):
            if isinstance(data.get(key), int):
                return data[key]
    return 0


def _strip(v) -> _Opt[str]:
    """Apna wraps matched text in <span> highlight tags — strip them."""
    if v is None:
        return None
    import re as _re
    s = _re.sub(r"<[^>]+>", "", str(v)).strip()
    return s or None


def _s(v) -> _Opt[str]:
    if v is None: return None
    s = str(v).strip(); return s if s else None


def _exp_years(c: dict) -> _Opt[float]:
    raw = (c.get("totalExperienceInYears") or c.get("totalExperience")
           or c.get("workExperience") or c.get("experience"))
    if raw is None: return None
    if isinstance(raw, (int, float)): return round(float(raw), 1)
    if isinstance(raw, dict):
        return round(float(raw.get("years") or 0) + float(raw.get("months") or 0) / 12, 1)
    if isinstance(raw, str):
        import re
        y = int(m.group(1)) if (m := re.search(r"(\d+)\s*yr", raw)) else 0
        mo = int(m.group(1)) if (m := re.search(r"(\d+)\s*mo", raw)) else 0
        return round(y + mo / 12, 1) if (y or mo) else None
    return None


def _sal_monthly(c: dict) -> _Opt[float]:
    """Return salary as MONTHLY rupees (the unit the whole system uses).

    Apna returns currentSalary as ANNUAL rupees (e.g. 324000 = ₹3.24L/yr), while
    jobs, all other adapters, scoring and outreach use monthly ₹. Convert large
    (clearly annual) figures to monthly so salary-fit scoring is comparable.
    """
    raw = c.get("ctc") or c.get("currentSalary") or c.get("salaryExpectation")
    if not isinstance(raw, (int, float)) or raw <= 0:
        return None
    val = float(raw)
    if val > 100000:          # > ₹1L means it's an annual figure → monthly
        val = val / 12
    return round(val, 2)


def _live_skills(c: dict) -> list[str]:
    raw = c.get("skills") or c.get("keySkills") or []
    if isinstance(raw, list):
        out = []
        for s in raw:
            val = (s.get("name") or s.get("label")) if isinstance(s, dict) else s
            out.append(_strip(val))
        return [x for x in out if x]
    return [x.strip() for x in _strip(raw).split(",")] if _strip(raw) else []


def _live_location(c: dict) -> _Opt[str]:
    raw = c.get("location") or c.get("currentCity") or c.get("city")
    if isinstance(raw, dict):
        return _s(raw.get("cityNameV2") or raw.get("cityName") or raw.get("label") or raw.get("name"))
    return _s(raw)


def _live_role(c: dict) -> _Opt[str]:
    cur = c.get("currentExperience")
    if isinstance(cur, dict):
        return _strip(cur.get("jobTitle") or cur.get("designation"))
    return _s(c.get("currentDesignation") or c.get("designation") or c.get("currentRole"))


def _live_employer(c: dict) -> _Opt[str]:
    cur = c.get("currentExperience")
    if isinstance(cur, dict):
        return _s(cur.get("companyName"))
    return _s(c.get("currentCompany") or c.get("companyName") or c.get("currentEmployer"))


def _live_education(c: dict) -> _Opt[str]:
    edu = c.get("education")
    if isinstance(edu, dict):
        return _s(edu.get("title") or edu.get("degree"))
    return _s(edu or c.get("highestQualification") or c.get("degree"))


def _live_id(c: dict) -> _Opt[str]:
    for k in ("candidateId", "id", "userId", "profileId"):
        if c.get(k): return str(c[k])
    return None


def _live_to_raw(c: dict) -> _Opt[RawCandidate]:
    name = _strip(c.get("fullName") or c.get("name") or c.get("candidateName"))
    if not name: return None
    cid = _live_id(c)
    return RawCandidate(
        name=name, source=CandidateSource.APNA,
        # Phone/email are locked in search results until "unlocked" with Apna
        # credits; the sourcing layer injects unlocked values into the dict
        # before calling this, so BOTH must be read here or they're lost.
        phone=_s(c.get("phone") or c.get("phoneNumber") or c.get("mobile")),
        email=_s(c.get("email") or c.get("emailId")),
        # Resume link comes back on unlock (injected into the dict by the sourcing
        # layer). Capture it or it's lost — Apna candidates then have a real CV
        # link on their profile instead of contact details only.
        resume_url=_s(c.get("resume_url") or c.get("resume_link") or c.get("resumeLink")),
        skills=_live_skills(c), experience_years=_exp_years(c),
        # Apna only gives current salary; use it as the expected-salary proxy too
        # so salary-fit scoring (which reads expected_salary) actually applies.
        current_salary=_sal_monthly(c), expected_salary=_sal_monthly(c),
        location=_live_location(c),
        current_role=_live_role(c),
        current_employer=_live_employer(c),
        education=_live_education(c),
        source_ref=f"apna:{cid}" if cid else None, raw_profile=str(c),
    )


def extract_unlocked_contact(data: dict) -> dict:
    """Pull phone/email from Apna's VIEW_PHONE_NUMBER response.

    Real response shape: {data: {data: [{candidate_id, phone_number, resume_link, ...}]}}
    """
    if not isinstance(data, dict):
        return {"phone": None, "email": None}
    inner = data.get("data", data)
    if isinstance(inner, dict):
        items = inner.get("data", [])
        if isinstance(items, list) and items:
            item = items[0]
            phone = _s(item.get("phone_number") or item.get("phone")
                        or item.get("phoneNumber") or item.get("mobile"))
            email = _s(item.get("email") or item.get("emailId"))
            resume = _s(item.get("resume_link"))
            return {"phone": phone, "email": email, "resume_link": resume}
        phone = _s(inner.get("phone_number") or inner.get("phone")
                    or inner.get("phoneNumber") or inner.get("mobile"))
        email = _s(inner.get("email") or inner.get("emailId"))
        return {"phone": phone, "email": email}
    return {"phone": None, "email": None}


def extract_all_unlocked_contacts(data: dict) -> dict[str, dict]:
    """Pull phone/email for EVERY candidate in a batch VIEW_PHONE_NUMBER response.

    Returns: {candidate_id: {"phone": str|None, "email": str|None, "resume_link": str|None}}
    Handles common shape variants:
      {data: {data: [{candidate_id, phone_number, ...}, ...]}}
      {data: [{candidate_id, phone_number, ...}, ...]}
      {results: [...]}
    """
    out: dict[str, dict] = {}
    if not isinstance(data, dict):
        return out
    inner = data.get("data", data)
    candidates_list = None
    if isinstance(inner, dict):
        for key in ("data", "candidates", "results", "items", "users"):
            if isinstance(inner.get(key), list):
                candidates_list = inner[key]
                break
    elif isinstance(inner, list):
        candidates_list = inner
    if not candidates_list:
        return out
    for item in candidates_list:
        if not isinstance(item, dict):
            continue
        cid = _s(item.get("candidate_id") or item.get("candidateId")
                 or item.get("user_id") or item.get("userId") or item.get("id"))
        if not cid:
            continue
        phone = _s(item.get("phone_number") or item.get("phone")
                   or item.get("phoneNumber") or item.get("mobile"))
        email = _s(item.get("email") or item.get("emailId"))
        resume = _s(item.get("resume_link") or item.get("resumeLink"))
        out[cid] = {"phone": phone, "email": email, "resume_link": resume}
    return out


def to_preview(c: dict) -> dict:
    return {
        "apna_id": _live_id(c) or "",
        "name": _strip(c.get("fullName") or c.get("name") or c.get("candidateName")) or "Unknown",
        "current_role": _live_role(c),
        "current_employer": _live_employer(c),
        "experience_years": _exp_years(c), "location": _live_location(c), "salary_monthly": _sal_monthly(c),
        "skills": _live_skills(c)[:8],
        "education": _live_education(c),
        "active_label": _s(c.get("activeOn") or c.get("lastActiveLabel") or c.get("activeLabel")),
        "unlocked": bool(_s(c.get("phone") or c.get("phoneNumber") or c.get("mobile"))),
        "raw": c,
    }
