from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field
from app.models.shortlist import ShortlistStatus


class ShortlistEntryCreate(BaseModel):
    job_id: int = Field(gt=0)
    candidate_id: int = Field(gt=0)
    score: float = Field(0.0, ge=0.0, le=100.0)
    score_breakdown: Optional[dict] = None
    status: ShortlistStatus = ShortlistStatus.PENDING
    # Direct API creation is an HR action, so the link defaults to manual.
    relationship_type: Optional[str] = "MANUALLY_ASSIGNED"


class ShortlistEntryUpdate(BaseModel):
    status: Optional[ShortlistStatus] = None
    recruiter_notes: Optional[str] = None
    change_reason: Optional[str] = None


class ShortlistEntryRead(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    job_id: int
    candidate_id: int
    score: float
    computed_score: Optional[float] = None
    score_breakdown: Optional[dict]
    recruiter_notes: Optional[str]
    status: ShortlistStatus
    relationship_type: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    # True when we have a real way to reach this candidate (valid email or mobile).
    # Computed per-request from the linked Candidate; not stored in the DB.
    reachable: Optional[bool] = None


class ShortlistStatusHistoryRead(BaseModel):
    model_config = {"from_attributes": True}

    id: int
    shortlist_entry_id: int
    from_status: Optional[ShortlistStatus]
    to_status: ShortlistStatus
    changed_at: datetime
    actor: Optional[str]
    reason: Optional[str]

