from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import (
    AttemptOutcome,
    Category,
    Channel,
    NotificationStatus,
)


def _strip_not_blank(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be blank")
    return value


class TemplateCreate(BaseModel):
    key: str = Field(min_length=1, max_length=64, pattern=r"^[a-z0-9_.-]+$")
    channel: Channel
    category: Category
    subject: str | None = Field(default=None, max_length=300)
    body: str = Field(min_length=1, max_length=5000)

    @field_validator("key", "body")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        return _strip_not_blank(value)


class TemplateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    key: str
    channel: Channel
    category: Category
    subject: str | None
    body: str
    is_active: bool
    created_at: datetime


class PreferenceUpsert(BaseModel):
    channel: Channel
    category: Category
    enabled: bool


class PreferenceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    channel: Channel
    category: Category
    enabled: bool
    updated_at: datetime


class NotificationCreate(BaseModel):
    user_id: str = Field(min_length=1, max_length=128)
    template_key: str = Field(min_length=1, max_length=64)
    variables: dict[str, str] = Field(default_factory=dict)

    @field_validator("user_id", "template_key")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        return _strip_not_blank(value)


class AttemptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    attempt_no: int
    outcome: AttemptOutcome
    error: str | None
    backoff_seconds: int
    created_at: datetime


class NotificationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    idempotency_key: str | None
    user_id: str
    template_key: str
    channel: Channel
    category: Category
    variables: dict
    rendered_subject: str | None
    rendered_body: str
    status: NotificationStatus
    suppress_reason: str | None
    next_attempt_at: datetime | None
    attempts: list[AttemptOut]
    created_at: datetime
    sent_at: datetime | None


class StatsOut(BaseModel):
    by_status: dict[str, int]
    by_channel: dict[str, int]
    total_attempts: int
    failed_attempts: int
