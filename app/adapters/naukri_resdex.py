"""Naukri Resdex live search adapter.

Session cookies must be pasted from Chrome (Profile 3 / Kirti's account after
Naukri Launcher login).  Cookies expire; refresh them by running
`naukri_launcher_open.py` and copying the cookie string from browser DevTools
(Application → Cookies → resdex.naukri.com) or from the curl the DevTools
"Copy as cURL" button generates.

Search flow
-----------
1. Resolve location text → Naukri location code via entity-detection API
2. POST advSearch with boolKeywords + location + experience
3. Parse response ``tuples`` → RawCandidate list
"""
from __future__ import annotations

import logging
import uuid
from typing import Optional

import asyncio

from curl_cffi.requests import AsyncSession as CurlSession

from app.adapters.base import BasePortalAdapter, RawCandidate
from app.models.candidate import CandidateSource

logger = logging.getLogger(__name__)

_SEARCH_URL = (
    "https://resdex.naukri.com/cloudgateway-resdex/"
    "recruiter-js-profile-listing-services/v0/search/results/advSearch"
)
_ENTITY_URL = (
    "https://resdex.naukri.com/cloudgateway-resdex/"
    "recruiter-data-directories-services/v0/entity/detection"
)
_CONTACT_PATH = (
    "https://resdex.naukri.com/cloudgateway-resdex/"
    "recruiter-js-profile-services/v0/companies/{company_id}/"
    "recruiters/{user_id}/jsprofile/contactdetails"
)
_QUOTA_URL = "https://resdex.naukri.com/v2/ajax/ubr/quota"

_BASE_HEADERS = {
    "accept": "application/json",
    "accept-language": "en-US,en;q=0.9,hi;q=0.8",
    "appid": "109",
    "clientid": "d3skt0p",
    "systemid": "employer",
    "origin": "https://resdex.naukri.com",
    "referer": "https://resdex.naukri.com/v3?activeTab=advSrch",
    "sec-ch-ua": '"Chromium";v="120", "Google Chrome";v="120", "Not-A.Brand";v="99"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "sec-fetch-dest": "empty",
    "sec-fetch-mode": "cors",
    "sec-fetch-site": "same-origin",
    "user-agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
}


def _tx_id() -> str:
    return f"adv{uuid.uuid4().hex[:20]}~~{uuid.uuid4().hex[:6]}"


def _cookies_to_dict(cookie_str: str) -> dict[str, str]:
    d: dict[str, str] = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" in part:
            k, _, v = part.partition("=")
            d[k.strip()] = v.strip()
    return d


def _extract_account(cookie_str: str) -> tuple[int, str, str]:
    """Return (company_id, user_id, email) from cookie string."""
    company_id = 0
    user_id = ""
    email = ""
    for part in cookie_str.split(";"):
        k, _, v = part.strip().partition("=")
        k = k.strip()
        v = v.strip()
        if k == "UNPC":
            try:
                company_id = int(v)
            except ValueError:
                pass
        elif k == "UNCC":
            user_id = v
        elif k == "lastLoggedInUser":
            email = v
    return company_id, user_id, email


class NaukriResdexAdapter(BasePortalAdapter):
    """Live candidate search via Naukri Resdex (Resume Database) API."""

    def __init__(self, cookies: str):
        self._cookies = cookies.strip()
        self._cookie_dict = _cookies_to_dict(self._cookies)
        self.company_id, self.user_id, self.user_email = _extract_account(self._cookies)
        if not self.user_email:
            self.user_email = "hr@kgirdharlal.com"

    @property
    def source(self) -> CandidateSource:
        return CandidateSource.NAUKRI

    # ── Helpers ──────────────────────────────────────────────────────────────

    def _headers(self, extra: dict | None = None) -> dict:
        h = {**_BASE_HEADERS, "x-transaction-id": _tx_id()}
        if extra:
            h.update(extra)
        return h

    async def _location_id(self, location: str) -> Optional[int]:
        """Resolve city name → Naukri globalID (e.g. 'Surat' → 64)."""
        try:
            async with CurlSession(impersonate="chrome120", timeout=10) as s:
                r = await s.post(
                    _ENTITY_URL,
                    headers=self._headers({"content-type": "application/json"}),
                    cookies=self._cookie_dict,
                    json={"location": [location.lower()]},
                )
                entities = r.json().get("locationEntities", [])
                if entities:
                    return int(entities[0]["globalID"])
        except Exception as exc:
            logger.warning("Naukri location lookup failed for '%s': %s", location, exc)
        return None

    # ── Public API ───────────────────────────────────────────────────────────

    async def health_check(self) -> bool:
        if not self._cookies or not self.company_id:
            return False
        try:
            async with CurlSession(impersonate="chrome120", timeout=8) as s:
                r = await s.get(_QUOTA_URL, headers=self._headers(), cookies=self._cookie_dict)
                return r.status_code == 200
        except Exception:
            return False

    async def get_quota(self) -> dict:
        """Return remaining view/email quota for the account."""
        try:
            async with CurlSession(impersonate="chrome120", timeout=8) as s:
                r = await s.get(_QUOTA_URL, headers=self._headers(), cookies=self._cookie_dict)
                if r.status_code >= 400:
                    return {}
                return r.json()
        except Exception as exc:
            logger.warning("Naukri quota check failed: %s", exc)
            return {}

    async def search(
        self,
        keywords: list[str] | str,
        location: Optional[str] = None,
        experience_min: Optional[float] = None,
        experience_max: Optional[float] = None,
        limit: int = 40,
    ) -> list[RawCandidate]:
        """Search Naukri Resdex and return RawCandidate list.

        Args:
            keywords:  List of strings or single string (e.g. ["Graphic Designer"])
            location:  City name (e.g. "Surat", "Mumbai") — resolved via API
            experience_min/max: Years of experience filter
            limit:     Max results (capped at 40 per Naukri page)
        """
        if not self._cookies or not self.company_id:
            logger.warning("NaukriResdex: missing cookies or company_id — returning empty")
            return []

        # Build boolean keyword string: each phrase wrapped in quotes and OR'd
        # so Naukri matches the exact phrase "AI Engineer" or "Data Engineer",
        # not any document that merely contains the words "AI" and "Engineer".
        if isinstance(keywords, list):
            kws = [k.strip() for k in keywords if k.strip()]
        else:
            kws = [k.strip() for k in keywords.split(",") if k.strip()]

        if len(kws) == 1:
            kw_str = f'"{kws[0]}"'
        else:
            kw_str = " OR ".join(f'"{k}"' for k in kws)
        use_bool = True  # always enable boolean mode so phrase quotes are honoured

        loc_id = await self._location_id(location) if location else None
        loc_list: list[str] = [str(loc_id)] if loc_id else []
        logger.info("NaukriResdex: boolKeywords=%r loc_id=%s", kw_str, loc_id)

        params: dict = {
            "ezKeywordsAny": [],
            "srchType": "adv",
            "ezKeywordsAll": [],
            "ezKeywordsExclude": [],
            "srchKeywordsIn": "ER",   # Entire Resume (catches title + skills + summary)
            "boolKeywords": kw_str,
            "booleanSearch": use_bool,
            "currentLocations": loc_list,
            "stateLocations": [],
            "otherLocations": "",
            "prefLocations": loc_list,
            "statePrefLocations": [],
            "prefLocationExactMatch": False,
            "prefLocationCriteria": False,
            "prefLocationChecked": bool(loc_list),
            "prefLocationDd": 0,   # 0 = current location (not preferred), tighter filter
            "currency": "rs",
            "searchOnZeroCtc": False,
            "noticePeriod": [0, 15, 30, 45, 60, 90],
            "gender": "n",
            "srchOnlyPhysicallyDisabled": False,
            "category": [],
            "allOrNewCV": "ALL",
            "srchOnlyMobileVerified": False,
            "srchOnlyEmailVerified": False,
            "srchOnlyCvUploaded": False,
            "industryIds": [],
            "excludeIndustryIds": [],
            "employeesInclude": [],
            "employeesIncludeState": "C",
            "employeesIncludeStrType": "ezkw",
            "employeesExclude": [],
            "employeesExcludeState": "C",
            "employeesExcludeStrType": "ezkw",
            "designation": [],
            "designationState": "C",
            "designationStrType": "ezkw",
            "fareaRoleIdsEntity": [],
            "selectedUgTab": -1,
            "ugInstitutes": [],
            "topUgInstituteTags": [],
            "ugEducationType": [0],
            "selectedPgTab": -1,
            "pgInstitutes": [],
            "topPgInstituteTags": [],
            "pgEducationType": [0],
            "selectedPpgTab": -1,
            "ppgInstitutes": [],
            "topPpgInstituteTags": [],
            "ppgEducationType": [0],
            "ugPgCombinationCriteria": True,
            "pgPgCombinationCriteria": True,
            "ugPpgCombinationCriteria": False,
            "ugCourseSpecIds": [],
            "pgCourseSpecIds": [],
            "ppgCourseSpecIds": [],
            "activeIn": 63,
            "resPerPage": min(limit, 40),
            "sortType": "RELEVANCE",
            "swrKeywords": "",
            "swrIncludeKeywords": [],
            "swrExcludeKeywords": [],
            "companyType": {"types": [], "search_in": ["C"]},
            "searchAssistTabRequest": False,
            "hiringForClient": None,
            "filterPreferredCompanies": False,
            "disabilityTypes": [],
            "womenReturningToWork": None,
            "exDefensePersonnelTypes": [],
        }

        if experience_min is not None or experience_max is not None:
            params["workExp"] = {
                "minExperience": int(experience_min or 0),
                "maxExperience": int(experience_max or 30),
            }

        body = {
            "advSearchParams": params,
            "miscellaneousInfo": {
                "companyId": self.company_id,
                "rdxUserId": self.user_id,
                "rdxUserName": self.user_email,
                "flowName": "search",
                "fetchClusters": False,
                "fetchResumeTuples": True,
            },
        }

        async def _do_search() -> "CurlSession":
            async with CurlSession(impersonate="chrome120", timeout=30) as s:
                return await s.post(
                    _SEARCH_URL,
                    headers=self._headers({"content-type": "application/json"}),
                    cookies=self._cookie_dict,
                    json=body,
                )

        # One automatic retry after a brief pause — handles transient rate-limit windows.
        for attempt in range(2):
            try:
                r = await _do_search()
            except Exception as exc:
                logger.error("NaukriResdex search connection error: %s", exc)
                return []

            if r.status_code not in (401, 403):
                break

            try:
                body_json = r.json()
                msg = body_json.get("message", "")
                err = body_json.get("error", "")
            except Exception:
                msg = ""
                err = ""

            # INVALID_DEVICE = Naukri fingerprinting rejected Python session;
            # route through browser relay (same path as CAPTCHA fallback).
            needs_relay = "captcha" in msg.lower() or "invalid_device" in err.lower()
            if not needs_relay:
                logger.error(
                    "NaukriResdex: session rejected (status=%d msg=%r err=%r) — "
                    "re-open resdex.naukri.com in Chrome with the extension running",
                    r.status_code, msg, err,
                )
                raise RuntimeError("naukri_captcha_required")

            if attempt == 0:
                logger.warning("NaukriResdex: blocked (%r/%r) — waiting 4s and retrying once...", msg, err)
                await asyncio.sleep(4)
            else:
                logger.error("NaukriResdex: still blocked after retry — raising for relay fallback.")
                raise RuntimeError("naukri_captcha_required")

        if r.status_code >= 400:
            logger.error("NaukriResdex search HTTP error: %d %s", r.status_code, r.text[:200])
            return []

        data = r.json()
        tuples = data.get("tuples", [])
        total = data.get("totalResumes", 0)
        self._last_sid: int = data.get("sid", 0)
        logger.info(
            "NaukriResdex: %d/%d results for '%s' in %s (sid=%s) | top-level keys=%s | snippet=%s",
            len(tuples), total, kw_str, location or "all", self._last_sid,
            list(data.keys())[:12],
            str(data)[:300],
        )
        return [self._to_raw(t) for t in tuples]

    async def get_contact(self, candidate_key: str, sid: int = 0) -> dict:
        """Fetch phone + email for one candidate (costs 1 view from quota).

        Args:
            candidate_key: the ``key`` field from the search result tuple
            sid:           search session ID (from the search response)

        Returns dict with keys: phone, email, phone_list, email_list, quota_consumed
        """
        contact_url = _CONTACT_PATH.format(
            company_id=self.company_id,
            user_id=self.user_id,
        )
        body = {
            "key": candidate_key,
            "hfFlowName": "search",
            "hiringForId": "",
            "source": "srp",
            "paramString": "",
            "fetchAppInstalledDetails": True,
            "sid": sid,
        }
        try:
            async with CurlSession(impersonate="chrome120", timeout=15) as s:
                r = await s.post(
                    contact_url,
                    headers=self._headers({"content-type": "application/json"}),
                    cookies=self._cookie_dict,
                    json=body,
                )
        except Exception as exc:
            return {"error": "network", "detail": str(exc)}

        if r.status_code in (401, 403):
            return {"error": "session_expired", "detail": "Session expired — refresh cookies"}
        if r.status_code == 402:
            return {"error": "quota_exhausted", "detail": "View quota exhausted"}
        if r.status_code >= 400:
            return {"error": f"http_{r.status_code}", "detail": r.text[:200]}

        data = r.json()
        logger.info("Naukri contact API response: %s", str(data)[:400])

        # Response: {mobileNo, phoneNo, parsedPhoneNos: [{number, type}], email, ...}
        phone_no = data.get("phoneNo") or data.get("mobileNo") or ""
        phone_list = [
            p["number"] for p in data.get("parsedPhoneNos", [])
            if p.get("number") and p.get("validIndianPhoneNumber")
        ]
        if not phone_list and phone_no:
            # strip country code prefix
            clean = phone_no.strip().split("(")[0].strip()
            if clean:
                phone_list = [clean]

        email = data.get("email")

        return {
            "candidate_key": candidate_key,
            "phone": phone_list[0] if phone_list else None,
            "email": email,
            "phone_list": phone_list,
            "email_list": [email] if email else [],
            "quota_consumed": True,
            "raw": data,
        }

    # ── Response parser ───────────────────────────────────────────────────────

    def _to_raw(self, t: dict) -> RawCandidate:
        skills_raw = t.get("keySkills") or ""
        skills = [s.strip() for s in skills_raw.split(",") if s.strip()]

        exp = t.get("experience") or {}
        exp_years: Optional[float] = None
        if isinstance(exp, dict):
            exp_years = round(
                (exp.get("years") or 0) + (exp.get("months") or 0) / 12, 1
            ) or None

        emp = t.get("employment") or {}
        current = emp.get("current") or {}
        current_employer = current.get("organization") or None
        current_role = current.get("designation") or None

        edu = t.get("education") or {}
        edu_label: Optional[str] = None
        for level in ("pg", "ug", "ppg"):
            e = edu.get(level)
            if e and e.get("course"):
                institute = e.get("institute", "")
                edu_label = f"{e['course']}" + (f" – {institute}" if institute else "")
                break

        notice_days: Optional[int] = None
        np_raw = t.get("noticePeriod")
        if np_raw is not None:
            notice_map = {0: 0, 15: 15, 30: 30, 45: 45, 60: 60, 90: 90}
            notice_days = notice_map.get(int(np_raw))

        cur_lac = t.get("fixedCtcLacs") or 0.0
        exp_lac = t.get("expectedCtcLacs") or 0.0

        return RawCandidate(
            name=t.get("jsUserName") or "Unknown",
            source=CandidateSource.NAUKRI,
            phone=None,           # requires separate "view contact" API call (costs quota)
            whatsapp=None,
            skills=skills,
            experience_years=exp_years,
            current_salary=round(float(cur_lac) * 100_000 / 12, 2) if cur_lac else None,
            expected_salary=round(float(exp_lac) * 100_000 / 12, 2) if exp_lac else None,
            location=t.get("currentLocation") or None,
            notice_period_days=notice_days,
            education=edu_label,
            current_employer=current_employer,
            current_role=current_role,
            raw_profile=t.get("jobTitle") or None,
            resume_url=t.get("cvPreviewRedirectionUrl") or None,
            # source_ref encodes uniqueId + contact key so UI can call get_contact without re-searching
            source_ref=f"naukri:{t.get('uniqueId', '')}:{t.get('key', '')}",
        )
