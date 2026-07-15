"""Designation (role title) hygiene: normalization, relevance matching, extraction.

Original values are always preserved for display — normalization exists only so
"UI/UX Designer", "UI-UX Designer" and "Ui Ux Designer" filter/match as one.
"""
from __future__ import annotations

import re
from typing import Optional

# Seniority/decoration prefixes that don't change what the role IS.
_PREFIX_RE = re.compile(
    r"^(sr\.?|jr\.?|senior|junior|lead|head|chief|principal|asst\.?|assistant|"
    r"associate|trainee|deputy)\s+", re.IGNORECASE)

# Words that appear in almost any title — useless for relevance matching.
_ROLE_STOPWORDS = frozenset({
    "the", "and", "of", "in", "at", "for", "a", "an", "cum", "-",
    "executive", "officer", "specialist", "professional", "staff",
})

# Same-role families: normalized forms that mean the same designation. Kept
# deliberately narrow — "graphic designer" must NOT equal "ui/ux designer".
_ROLE_FAMILIES: list[set[str]] = [
    {"ui ux designer", "ux designer", "ui designer", "user experience designer",
     "user interface designer", "product designer"},
    {"software developer", "software engineer", "software programmer"},
    {"electrical engineer", "electrical design engineer"},
    {"electronics engineer", "electronics and communication engineer",
     "electronic and communication engineer", "ece engineer"},
    {"cad designer", "cad engineer", "design engineer", "mechanical design engineer"},
    {"hr executive", "hr recruiter", "human resources executive", "talent acquisition executive"},
    {"accountant", "accounts executive", "accounts officer"},
]

# Titles that mark a confirmed fresher/trainee rather than a designation.
_FRESHER_TITLES = frozenset({"fresher", "student", "intern", "trainee", "graduate"})


def normalize_role(text: Optional[str]) -> str:
    """Lowercased, punctuation-collapsed, seniority-stripped form for matching.

    'Sr. UI/UX Designer' -> 'ui ux designer'. Empty string when nothing usable.
    """
    if not text:
        return ""
    s = re.sub(r"[/\-_,&+()|]", " ", str(text).lower())
    s = re.sub(r"\s+", " ", s).strip()
    for _ in range(3):  # strip stacked prefixes ("Senior Lead ...")
        stripped = _PREFIX_RE.sub("", s)
        if stripped == s:
            break
        s = stripped.strip()
    return s


def is_fresher_title(text: Optional[str]) -> bool:
    return normalize_role(text) in _FRESHER_TITLES


def roles_match(candidate_role: Optional[str], job_role: Optional[str]) -> bool:
    """Relevance match between a candidate designation and a job designation.

    True when: normalized-equal, in the same curated family, or they share a
    meaningful (non-stopword) token majority. Never matches on generic words
    alone — 'Graphic Designer' vs 'UI/UX Designer' shares only 'designer' and
    stays unmatched.
    """
    a, b = normalize_role(candidate_role), normalize_role(job_role)
    if not a or not b:
        return False
    if a == b or a in b or b in a:
        return True
    for family in _ROLE_FAMILIES:
        if a in family and b in family:
            return True
    ta = {w for w in a.split() if w not in _ROLE_STOPWORDS}
    tb = {w for w in b.split() if w not in _ROLE_STOPWORDS}
    if not ta or not tb:
        return False
    # Two or more meaningful shared words = related titles. One shared generic
    # word ("designer", "engineer", "manager") is never enough.
    return len(ta & tb) >= 2


# ── Resume headline extraction ────────────────────────────────────────────────
_DESIGNATION_LABEL_RE = re.compile(
    r"(?:designation|current\s+(?:role|designation|position)|job\s+title|position|role)\s*[:\-–]\s*(.{3,80})",
    re.IGNORECASE)

_TITLE_WORDS_RE = re.compile(
    r"\b(engineer|developer|designer|manager|executive|analyst|consultant|"
    r"technician|accountant|recruiter|architect|supervisor|operator|scientist|"
    r"administrator|coordinator)\b", re.IGNORECASE)


def extract_designation_from_resume(text: Optional[str]) -> Optional[str]:
    """Best-effort designation from resume text; None when nothing trustworthy.

    Only two conservative signals: an explicit 'Designation:'-style label, or a
    short title-looking line in the header area. Never derived from skills.
    """
    if not text:
        return None
    m = _DESIGNATION_LABEL_RE.search(text)
    if m:
        cand = m.group(1).splitlines()[0].strip(" .|,")
        if 3 <= len(cand) <= 80:
            return cand
    for line in text.splitlines()[:10]:
        s = line.strip(" .|,")
        if 3 <= len(s) <= 60 and len(s.split()) <= 5 and _TITLE_WORDS_RE.search(s) \
                and "@" not in s and not any(ch.isdigit() for ch in s):
            return s
    return None
