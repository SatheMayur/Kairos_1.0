"""Location matching — is a candidate local to a job's city?

Kirti interviews in person, so for a Surat role she only wants Surat-based
candidates (and Ahmedabad people for the Ahmedabad/Bookends roles). This decides
whether a candidate is "local" to a given job, tolerating spelling, nearby-area
names, and an explicit willingness to relocate. It never deletes anyone — callers
use it to flag/hide out-of-area candidates, which stays fully reversible.
"""
from __future__ import annotations

import re
from typing import Optional

# Areas/synonyms that should count as the same city. Keeps "Ichchhapor",
# "Pal", "Adajan" (all Surat localities) matching a "Surat" job, etc.
_CITY_ALIASES = {
    "surat": {"surat", "ichchhapor", "ichhapore", "pal", "adajan", "katargam",
              "varachha", "vesu", "piplod", "hazira", "udhna", "sachin", "kamrej"},
    "ahmedabad": {"ahmedabad", "amdavad", "ambli", "bopal", "sg highway", "satellite",
                  "maninagar", "naroda", "vastrapur", "gota", "chandkheda"},
}

# Cities close enough to commute / easy relocation. Keyed by the canonical city
# of the JOB; a candidate in one of these counts as "nearby" (medium-positive),
# not "local", and is still shown in the main list by default.
_NEARBY_CITIES = {
    "surat": {"navsari", "bardoli", "kadodara", "olpad", "kim", "kosamba",
              "ankleshwar", "bharuch", "valsad", "vapi", "vyara", "mandvi"},
    "ahmedabad": {"gandhinagar", "sanand", "kalol", "mehsana", "nadiad", "kheda"},
}

# A job whose location reads remote/anywhere never penalises candidate location.
_REMOTE_RE = re.compile(r"\b(remote|wfh|work from home|pan[\s-]?india|anywhere)\b", re.I)

_RELOCATE_RE = re.compile(
    r"\b(willing to relocate|open to relocat|ready to relocate|can relocate|"
    r"relocat\w* (?:to|anywhere)|open to relocation|willing to shift|ready to shift)\b",
    re.I,
)


def _norm(s: Optional[str]) -> str:
    return re.sub(r"[^a-z\s]", " ", (s or "").lower())


def willing_to_relocate(text: Optional[str]) -> bool:
    return bool(text and _RELOCATE_RE.search(text))


def _tokens_for_city(city: str) -> set[str]:
    c = _norm(city).strip()
    for base, aliases in _CITY_ALIASES.items():
        if base in c or c in aliases:
            return aliases | {base}
    # Unknown city → just its own words (first token is usually the city name).
    return {w for w in c.split() if len(w) > 2} or ({c} if c else set())


def is_local_to_job(candidate_location: Optional[str],
                    job_location: Optional[str],
                    *, relocate_text: Optional[str] = None) -> bool:
    """True if the candidate should be treated as local to the job's city.

    - No job city set  → everyone is "local" (don't filter when we can't compare).
    - No candidate city → treat as local (unknown; don't hide on missing data).
    - Candidate explicitly willing to relocate → local.
    - Otherwise → the candidate's location must share a word/alias with the job city.
    """
    if not job_location or not job_location.strip():
        return True
    if not candidate_location or not candidate_location.strip():
        return True
    if willing_to_relocate(relocate_text) or willing_to_relocate(candidate_location):
        return True
    cand = _norm(candidate_location)
    city_tokens = _tokens_for_city(job_location)
    return any(tok in cand for tok in city_tokens)


def job_is_remote(job_location: Optional[str]) -> bool:
    return bool(job_location and _REMOTE_RE.search(job_location))


def _canonical_city(location: str) -> Optional[str]:
    """Map a free-text location onto a known canonical city, if any."""
    text = _norm(location)
    for base, aliases in _CITY_ALIASES.items():
        if base in text or any(a in text for a in aliases):
            return base
    return None


def classify_location(candidate_location: Optional[str],
                      job_location: Optional[str],
                      *, relocate_text: Optional[str] = None) -> str:
    """Classify a candidate's location AGAINST a job's location.

    Returns one of:
      "local"       — same city (incl. locality aliases: Pal/Adajan/… → Surat)
      "nearby"      — commutable neighbour city (Navsari/Bardoli/… for Surat)
      "relocate"    — different city but explicitly willing to relocate
      "outstation"  — different city/state, no relocation signal
      "missing"     — candidate location unknown (never assume local)
      "any"         — job has no location or is remote/pan-India: no comparison

    This NEVER hides anyone by itself — callers decide how each class is shown,
    ranked, or gated (e.g. outstation excluded from auto-outreach).
    """
    if not job_location or not job_location.strip() or job_is_remote(job_location):
        return "any"
    if not candidate_location or not candidate_location.strip():
        return "missing"
    cand = _norm(candidate_location)
    if any(tok in cand for tok in _tokens_for_city(job_location)):
        return "local"
    job_city = _canonical_city(job_location) or _norm(job_location).strip().split()[0]
    for near in _NEARBY_CITIES.get(job_city, set()):
        if near in cand:
            return "nearby"
    if willing_to_relocate(relocate_text) or willing_to_relocate(candidate_location):
        return "relocate"
    return "outstation"


# Score adjustment per class for the lightweight sourcing ranker. Outstation is
# strongly negative (not merely 0) so a big skill overlap can't out-rank being
# in the wrong state for an on-site role.
LOCATION_SCORE = {
    "local": 2.0,
    "nearby": 1.0,
    "relocate": 0.5,
    "missing": 0.0,
    "any": 0.0,
    "outstation": -3.0,
}


def classify_candidate_for_job(candidate, job) -> str:
    """classify_location() for Candidate + Job ORM rows."""
    relo = getattr(candidate, "raw_profile", None) or getattr(candidate, "notes", None)
    return classify_location(
        getattr(candidate, "location", None),
        getattr(job, "location", None),
        relocate_text=relo,
    )


def out_of_area(candidate, job) -> bool:
    """Convenience wrapper for Candidate + Job ORM rows."""
    relo = getattr(candidate, "raw_profile", None) or getattr(candidate, "notes", None)
    return not is_local_to_job(
        getattr(candidate, "location", None),
        getattr(job, "location", None),
        relocate_text=relo,
    )
