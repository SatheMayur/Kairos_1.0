from datetime import datetime
from typing import Optional
from pydantic import BaseModel, EmailStr, Field
from app.models.candidate import CandidateSource


# Sane bounds so garbage (negative, 2.6-billion salaries, 500-year experience)
# can't be stored. Shared by Create and Update. Monthly INR salaries.
_EXP_YEARS = Field(default=None, ge=0, le=60)
_SALARY = Field(default=None, ge=0, le=10_000_000)   # ₹1cr/mo ceiling
_NOTICE = Field(default=None, ge=0, le=365)


class CandidateCreate(BaseModel):
    name: str
    email: Optional[str] = None
    phone: Optional[str] = None
    whatsapp: Optional[str] = None
    skills: list[str] = Field(default_factory=list)
    experience_years: Optional[float] = _EXP_YEARS
    current_salary: Optional[float] = _SALARY
    expected_salary: Optional[float] = _SALARY
    location: Optional[str] = None
    notice_period_days: Optional[int] = _NOTICE
    education: Optional[str] = None
    current_employer: Optional[str] = None
    current_role: Optional[str] = None
    raw_profile: Optional[str] = None
    resume_url: Optional[str] = None
    source: CandidateSource = CandidateSource.MANUAL
    source_ref: Optional[str] = None


class CandidateUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    whatsapp: Optional[str] = None
    skills: Optional[list[str]] = None
    experience_years: Optional[float] = _EXP_YEARS
    current_salary: Optional[float] = _SALARY
    expected_salary: Optional[float] = _SALARY
    location: Optional[str] = None
    notice_period_days: Optional[int] = _NOTICE
    education: Optional[str] = None
    current_employer: Optional[str] = None
    current_role: Optional[str] = None


class CandidateJobLink(BaseModel):
    """One job a candidate is linked to, via their shortlist entry."""
    job_id: int
    job_title: str
    relationship_type: Optional[str] = None
    status: Optional[str] = None


class CandidateRead(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    name: str
    email: Optional[str]
    phone: Optional[str]
    whatsapp: Optional[str]
    skills: list[str]
    experience_years: Optional[float]
    current_salary: Optional[float]
    expected_salary: Optional[float]
    location: Optional[str]
    notice_period_days: Optional[int]
    education: Optional[str]
    current_employer: Optional[str]
    current_role: Optional[str]
    source: CandidateSource
    source_ref: Optional[str]
    # Provenance of current_role: MANUAL / PORTAL / WHATSAPP / RESUME (nullable
    # on legacy rows). MANUAL means HR-confirmed.
    designation_source: Optional[str] = None
    created_at: datetime
    # Jobs this candidate is linked to (shortlist rows). Populated only when the
    # list endpoint is called with include_jobs=1; None otherwise so existing
    # consumers see no behaviour change.
    jobs: Optional[list[CandidateJobLink]] = None
