from __future__ import annotations

import enum
import uuid
from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db import Base, UTCDateTime


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(UTC)


class Channel(str, enum.Enum):
    email = "email"
    sms = "sms"
    push = "push"


class Category(str, enum.Enum):
    transactional = "transactional"
    marketing = "marketing"


class NotificationStatus(str, enum.Enum):
    queued = "queued"
    sent = "sent"
    failed = "failed"
    suppressed = "suppressed"


class AttemptOutcome(str, enum.Enum):
    success = "success"
    failure = "failure"


class NotificationTemplate(Base):
    __tablename__ = "notification_templates"
    __table_args__ = (
        UniqueConstraint("key", name="uq_template_key"),
        Index("ix_template_channel_category", "channel", "category"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[Channel] = mapped_column(Enum(Channel), nullable=False)
    category: Mapped[Category] = mapped_column(Enum(Category), nullable=False)
    subject: Mapped[str | None] = mapped_column(String(300), nullable=True)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=_now
    )


class UserPreference(Base):
    """Per-user opt-in/out per (channel, category). Absence means enabled."""

    __tablename__ = "user_preferences"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "channel", "category", name="uq_preference_user_chan_cat"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    channel: Mapped[Channel] = mapped_column(Enum(Channel), nullable=False)
    category: Mapped[Category] = mapped_column(Enum(Category), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=_now, onupdate=_now
    )


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("idempotency_key", name="uq_notification_idempotency"),
        Index("ix_notification_user_status", "user_id", "status"),
        Index("ix_notification_due", "status", "next_attempt_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    idempotency_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True
    )
    fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    channel: Mapped[Channel] = mapped_column(Enum(Channel), nullable=False)
    category: Mapped[Category] = mapped_column(Enum(Category), nullable=False)
    variables: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    rendered_subject: Mapped[str | None] = mapped_column(
        String(300), nullable=True
    )
    rendered_body: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[NotificationStatus] = mapped_column(
        Enum(NotificationStatus), nullable=False, default=NotificationStatus.queued
    )
    suppress_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # When the worker may next attempt delivery (backoff is waited out
    # by the worker polling this column, not slept in the HTTP request).
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    # Worker claim/lease: only the holder of claim_token may finalize
    # an attempt; an expired lease makes the row claimable again, which
    # is how notifications abandoned by a crashed worker are recovered.
    claim_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    claimed_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    # Monotonic fencing token: incremented on EVERY claim, never reused.
    # Passed to the sender so a provider can reject a stale owner whose
    # lease expired mid-send (a lower generation arriving after a higher
    # one), and checked on renew/finalize so the old owner cannot write.
    claim_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=_now
    )
    sent_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )

    attempts: Mapped[list[DeliveryAttempt]] = relationship(
        back_populates="notification",
        cascade="all, delete-orphan",
        order_by="DeliveryAttempt.attempt_no",
    )


class DeliveryAttempt(Base):
    __tablename__ = "delivery_attempts"
    __table_args__ = (
        UniqueConstraint(
            "notification_id", "attempt_no", name="uq_attempt_notification_no"
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    notification_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("notifications.id"), nullable=False, index=True
    )
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    outcome: Mapped[AttemptOutcome] = mapped_column(
        Enum(AttemptOutcome), nullable=False
    )
    error: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # Delay the worker waits before the NEXT attempt (2**(n-1)s),
    # materialized as notifications.next_attempt_at at failure time.
    backoff_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=_now
    )

    notification: Mapped[Notification] = relationship(back_populates="attempts")
