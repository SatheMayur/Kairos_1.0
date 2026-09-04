"""Unit tests for JD analyzer."""
import pytest
from app.services.jd_analyzer import analyze_jd


SAMPLE_JD = """
Sr. Python Developer

We are looking for an experienced Python Developer to join our team in Bangalore.

Requirements:
- 3-6 years of experience in Python, FastAPI, and SQL
- Strong knowledge of Docker, AWS, and REST API
- B.Tech / B.E. in Computer Science or related field
- Notice period: 30 days or less

Salary: ₹12-18 LPA
Job Type: Full-time
"""


def test_extracts_skills():
    result = analyze_jd(SAMPLE_JD)
    skills_lower = [s.lower() for s in result.skills]
    assert "python" in skills_lower
    assert "fastapi" in skills_lower
    assert "sql" in skills_lower
    assert "docker" in skills_lower
    assert "aws" in skills_lower


def test_extracts_experience():
    result = analyze_jd(SAMPLE_JD)
    assert result.experience_min == 3.0
    assert result.experience_max == 6.0


def test_extracts_location():
    result = analyze_jd(SAMPLE_JD)
    assert result.location == "Bangalore"


def test_extracts_education():
    result = analyze_jd(SAMPLE_JD)
    assert result.education in ("B.Tech", "B.E.")


def test_extracts_notice_period():
    result = analyze_jd(SAMPLE_JD)
    assert result.notice_period_days == 30


def test_extracts_job_type():
    result = analyze_jd(SAMPLE_JD)
    assert result.job_type == "full-time"


def test_empty_jd_returns_defaults():
    result = analyze_jd("")
    assert result.skills == []
    assert result.experience_min is None
    assert result.salary_min is None


def test_extracts_salary():
    # Job records store MONTHLY INR — LPA figures must be normalised (÷12).
    jd = "Salary: ₹15 LPA to ₹20 LPA"
    result = analyze_jd(jd)
    assert result.salary_min == 125_000.0
    assert result.salary_max == 166_667.0


def test_entry_level_jd_allows_freshers():
    jd = "Job Title: Server. Work Experience: Entry-level or 1 year of experience. Location: Surat"
    result = analyze_jd(jd)
    assert result.fresher_allowed is True


def test_fresh_graduates_jd_allows_freshers():
    jd = "Work Experience: Open to Experienced Professionals and Fresh Graduates"
    result = analyze_jd(jd)
    assert result.fresher_allowed is True


def test_hospitality_skill_phrases_are_concise():
    jd = """
    Server

    Qualifications:
    Ability to effectively communicate with guests and colleagues.
    Dedication to providing exceptional customer service and guest handling.
    Strong guest service orientation with excellent communication and interpersonal skills.
    """
    result = analyze_jd(jd)
    skills_lower = [s.lower() for s in result.skills]
    assert "customer service" in skills_lower
    assert "guest handling" in skills_lower
    assert "and customer service skills" not in skills_lower
    assert all(len(skill.split()) <= 7 for skill in result.skills)
