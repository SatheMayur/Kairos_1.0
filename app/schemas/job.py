from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field
from app.models.job import JobStatus, DeactivationReason


class JobCreate(BaseModel):
    title: str
    company: Optional[str] = None
    raw_jd: Optional[str] = None
    skills: list[str] = Field(default_factory=list)
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    location: Optional[str] = None
    notice_period_days: Optional[int] = None
    education: Optional[str] = None
    job_type: Optional[str] = None
    description: Optional[str] = None
    # True/False when confirmed; None = not configured (no fresher relaxation)
    fresher_allowed: Optional[bool] = None
    status: JobStatus = JobStatus.ACTIVE


class JobUpdate(BaseModel):
    title: Optional[str] = None
    company: Optional[str] = None
    raw_jd: Optional[str] = None
    skills: Optional[list[str]] = None
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    location: Optional[str] = None
    notice_period_days: Optional[int] = None
    education: Optional[str] = None
    job_type: Optional[str] = None
    description: Optional[str] = None
    fresher_allowed: Optional[bool] = None
    status: Optional[JobStatus] = None


class ToggleActiveRequest(BaseModel):
    active: bool
    reason: Optional[DeactivationReason] = None


class JobRead(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    title: str
    company: Optional[str]
    skills: list[str]
    experience_min: Optional[float]
    experience_max: Optional[float]
    salary_min: Optional[float]
    salary_max: Optional[float]
    location: Optional[str]
    notice_period_days: Optional[int]
    education: Optional[str]
    job_type: Optional[str]
    description: Optional[str]
    fresher_allowed: Optional[bool] = None
    status: JobStatus
    is_active: bool
    deactivation_reason: Optional[str] = None
    opened_at: Optional[datetime] = None
    paused_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    reopened_at: Optional[datetime] = None
    deactivated_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class JobDetailRead(JobRead):
    raw_jd: Optional[str] = None


class JDAnalysisResult(BaseModel):
    """Structured output from the JD analyzer service."""
    title: Optional[str] = None
    raw_jd: Optional[str] = None
    # True only when the JD explicitly welcomes freshers; None = not stated.
    fresher_allowed: Optional[bool] = None
    skills: list[str] = Field(default_factory=list)
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    location: Optional[str] = None
    notice_period_days: Optional[int] = None
    education: Optional[str] = None
    job_type: Optional[str] = None
    description: Optional[str] = None
