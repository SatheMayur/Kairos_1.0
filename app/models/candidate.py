"""Candidate model — single source of truth for applicant data."""
import enum
from datetime import datetime
from typing import Optional
from sqlalchemy import String, Text, Integer, Float, DateTime, Enum as SAEnum, JSON
from sqlalchemy.orm import Mapped, mapped_column
from app.database import Base


class CandidateSource(str, enum.Enum):
    LINKEDIN = "LINKEDIN"
    INDEED = "INDEED"
    NAUKRI = "NAUKRI"
    APNA = "APNA"
    WORKINDIA = "WORKINDIA"
    JOBHAI = "JOBHAI"
    INTERNSHALA = "INTERNSHALA"
    FRESHERSWORLD = "FRESHERSWORLD"
    SHINE = "SHINE"
    PLACEMENTINDIA = "PLACEMENTINDIA"
    QUIKR = "QUIKR"
    CLICKINDIA = "CLICKINDIA"
    OLX = "OLX"
    JORA = "JORA"
    FOUNDIT = "FOUNDIT"
    MANUAL = "MANUAL"
    MOCK = "MOCK"


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[Optional[str]] = mapped_column(String(255), index=True)
    phone: Mapped[Optional[str]] = mapped_column(String(50))
    whatsapp: Mapped[Optional[str]] = mapped_column(String(50))

    from sqlalchemy.orm import validates
    @validates('phone', 'whatsapp')
    def validate_phone_number(self, key, value):
        from app.utils.phone import normalize_indian_mobile
        if not value:
            return None
        mobile = normalize_indian_mobile(value)
        if mobile:
            return f"+91{mobile}"
        import re
        cleaned = re.sub(r"[^\d+]", "", str(value))
        # Reject pure-garbage input ("abcdefghij", "phone here", "NA"): keep the
        # cleaned form only if it holds enough real digits to be a phone number.
        # Fewer than 8 digits → store nothing rather than junk.
        digits = re.sub(r"\D", "", cleaned)
        return cleaned if len(digits) >= 8 else None

    # Profile fields
    skills: Mapped[Optional[list]] = mapped_column(JSON, default=list)
    experience_years: Mapped[Optional[float]] = mapped_column(Float)
    current_salary: Mapped[Optional[float]] = mapped_column(Float)
    expected_salary: Mapped[Optional[float]] = mapped_column(Float)
    location: Mapped[Optional[str]] = mapped_column(String(255))
    notice_period_days: Mapped[Optional[int]] = mapped_column(Integer)
    education: Mapped[Optional[str]] = mapped_column(String(255))
    current_employer: Mapped[Optional[str]] = mapped_column(String(255))
    current_role: Mapped[Optional[str]] = mapped_column(String(255))
    raw_profile: Mapped[Optional[str]] = mapped_column(Text)
    resume_url: Mapped[Optional[str]] = mapped_column(String(512))

    # Source tracking
    source: Mapped[CandidateSource] = mapped_column(
        SAEnum(CandidateSource), default=CandidateSource.MANUAL
    )
    source_ref: Mapped[Optional[str]] = mapped_column(String(512))

    # Where current_role (the designation) came from: MANUAL / PORTAL / WHATSAPP /
    # RESUME. MANUAL is HR-confirmed — automated flows must never overwrite it.
    # Nullable: legacy rows predate the field.
    designation_source: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow
    )

    def __repr__(self) -> str:
        return f"<Candidate id={self.id} name={self.name!r} source={self.source}>"
