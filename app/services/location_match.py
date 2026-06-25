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


def out_of_area(candidate, job) -> bool:
    """Convenience wrapper for Candidate + Job ORM rows."""
    relo = getattr(candidate, "raw_profile", None) or getattr(candidate, "notes", None)
    return not is_local_to_job(
        getattr(candidate, "location", None),
        getattr(job, "location", None),
        relocate_text=relo,
    )
