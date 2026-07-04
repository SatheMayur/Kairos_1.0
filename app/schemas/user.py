"""Pydantic schemas for user management API."""
from datetime import datetime
from typing import Optional
from pydantic import BaseModel, Field
from app.models.user import UserRole


class UserCreate(BaseModel):
    username: str = Field(..., min_length=2, max_length=100)
    display_name: str = Field(..., min_length=1, max_length=255)
    email: Optional[str] = None
    password: str = Field(..., min_length=6)
    role: UserRole = UserRole.RECRUITER


class UserUpdate(BaseModel):
    display_name: Optional[str] = None
    email: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None


class UserRead(BaseModel):
    id: int
    username: str
    display_name: str
    email: Optional[str] = None
    role: UserRole
    is_active: bool
    created_at: datetime
    last_login_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class PasswordChange(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=6)


class PasswordReset(BaseModel):
    new_password: str = Field(..., min_length=6)
