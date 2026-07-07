"""The Unassigned bucket — a sentinel Job that holds WhatsApp leads who
haven't said which role they want yet.

Before this, a lead whose first message was just "Hello" landed in the pipeline
of whichever ACTIVE job happened to be first — an arbitrary assignment that
showed up as a wrong job on their profile. Now such leads sit in this bucket,
the agent asks which role they're after, and the moment their interest is clear
their pipeline entry AND conversation thread move to the real job.

The bucket is a real Job row (so pipeline/kanban/profile screens all work
unchanged) kept PAUSED so no job automation — outreach, follow-ups, sourcing —
ever runs on it. It is identified by its exact title.
"""
from __future__ import annotations

import re

from sqlalchemy import select

UNASSIGNED_JOB_TITLE = "General Inquiry (Unassigned)"

# Words that appear in chatter and in most job titles alike — never enough on
# their own to say the person means a specific role.
_STOP_WORDS = {
    "the", "a", "an", "and", "or", "of", "for", "in", "at", "to", "with",
    "job", "role", "position", "vacancy", "opening", "work", "i", "am", "is",
    "me", "my", "want", "need", "interested", "any", "please", "sir", "madam",
}


async def get_or_create_unassigned_job(db):
    """Return the bucket Job, creating it once if missing."""
    from app.models.job import Job, JobStatus

    res = await db.execute(select(Job).where(Job.title == UNASSIGNED_JOB_TITLE))
    job = res.scalars().first()
    if not job:
        job = Job(
            title=UNASSIGNED_JOB_TITLE,
            company="K. Girdharlal International",
            description=(
                "Holding bucket for WhatsApp leads who haven't said which role they "
                "want yet. The agent asks them; as soon as their interest is clear "
                "they move to that job's pipeline automatically. Kept PAUSED so no "
                "job automation (outreach, follow-ups, sourcing) ever runs on it."
            ),
            status=JobStatus.PAUSED,
        )
        db.add(job)
        await db.flush()
    return job


def is_unassigned_job(job) -> bool:
    return job is not None and (job.title or "") == UNASSIGNED_JOB_TITLE


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", (text or "").lower())) - _STOP_WORDS


def match_role_from_text(text: str | None, jobs: list) -> object | None:
    """Deterministic pick of one job from *jobs* based on the person's message.

    1. A lone menu number ("1", "option 2") → that item of the list.
    2. The full job title quoted in the message → that job.
    3. Title-word overlap (stop-words removed) → the job sharing the MOST words,
       only when it beats every other job (ties are ambiguous → None).
    Returns None when nothing is clear — the caller should ask, not guess.
    """
    t = (text or "").strip().lower()
    if not t or not jobs:
        return None

    m = re.fullmatch(r"\D*(\d{1,2})\D*", t)
    if m:
        idx = int(m.group(1)) - 1
        return jobs[idx] if 0 <= idx < len(jobs) else None

    words = _tokens(t)
    best, best_hits, tied = None, 0, False
    for j in jobs:
        title = (j.title or "").lower()
        if title and title in t:
            return j
        hits = len(_tokens(title) & words)
        if hits > best_hits:
            best, best_hits, tied = j, hits, False
        elif hits == best_hits and hits > 0:
            tied = True
    return best if (best_hits > 0 and not tied) else None


def roles_menu_message(jobs: list) -> str:
    """The clarifying question the agent sends while a lead sits in the bucket."""
    lines = "\n".join(f"{i + 1}. {j.title}" for i, j in enumerate(jobs))
    return (
        "Thanks for reaching out to K. Girdharlal International! 😊 "
        "Which of our open roles are you interested in?\n\n"
        f"{lines}\n\n"
        "Please reply with the number or the role name."
    )
