from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import settings
from app.models import (
    AttemptOutcome,
    Category,
    Channel,
    DeliveryAttempt,
    Notification,
    NotificationStatus,
    NotificationTemplate,
    UserPreference,
)
from app.rendering import TemplateSyntaxError, extract_variables, render
from app.senders import DeliveryError, Sender


class NotifyError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


# ------------------------------------------------------------------ templates


def create_template(
    db: Session,
    *,
    key: str,
    channel: Channel,
    category: Category,
    subject: str | None,
    body: str,
) -> NotificationTemplate:
    for text in (subject, body):
        if text is None:
            continue
        try:
            extract_variables(text)
        except TemplateSyntaxError as exc:
            raise NotifyError(422, f"invalid template syntax: {exc}") from exc
    existing = db.scalar(
        select(NotificationTemplate).where(NotificationTemplate.key == key)
    )
    if existing is not None:
        raise NotifyError(409, f"template key already exists: {key}")
    template = NotificationTemplate(
        key=key, channel=channel, category=category, subject=subject, body=body
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    return template


def get_template_or_404(db: Session, key: str) -> NotificationTemplate:
    template = db.scalar(
        select(NotificationTemplate).where(NotificationTemplate.key == key)
    )
    if template is None:
        raise NotifyError(404, f"template not found: {key}")
    return template


# ---------------------------------------------------------------- preferences


def upsert_preference(
    db: Session,
    *,
    user_id: str,
    channel: Channel,
    category: Category,
    enabled: bool,
) -> UserPreference:
    pref = db.scalar(
        select(UserPreference).where(
            UserPreference.user_id == user_id,
            UserPreference.channel == channel,
            UserPreference.category == category,
        )
    )
    if pref is None:
        pref = UserPreference(
            user_id=user_id, channel=channel, category=category, enabled=enabled
        )
        db.add(pref)
    else:
        pref.enabled = enabled
        pref.updated_at = datetime.now(UTC)
    db.commit()
    db.refresh(pref)
    return pref


def list_preferences(db: Session, user_id: str) -> list[UserPreference]:
    return list(
        db.scalars(
            select(UserPreference)
            .where(UserPreference.user_id == user_id)
            .order_by(UserPreference.channel, UserPreference.category)
        ).all()
    )


def _is_suppressed(
    db: Session, *, user_id: str, channel: Channel, category: Category
) -> bool:
    """Opt-out suppresses marketing only; transactional always sends.

    Absence of a preference row means enabled (default opt-in).
    """
    if category is Category.transactional:
        return False
    pref = db.scalar(
        select(UserPreference).where(
            UserPreference.user_id == user_id,
            UserPreference.channel == channel,
            UserPreference.category == category,
        )
    )
    return pref is not None and not pref.enabled


# --------------------------------------------------------------- notifications


def _fingerprint(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _dispatch(db: Session, notification: Notification, sender: Sender) -> None:
    """Attempt delivery synchronously, persisting every attempt.

    Backoff is recorded (2**(n-1) seconds a worker would wait before the
    next try) but not slept: this demo dispatches in-process. A queued
    worker would claim rows with status='queued' and sleep between tries.
    """
    for attempt_no in range(1, settings.max_attempts + 1):
        backoff = 0 if attempt_no == settings.max_attempts else 2 ** (attempt_no - 1)
        try:
            sender.send(
                channel=notification.channel,
                user_id=notification.user_id,
                subject=notification.rendered_subject,
                body=notification.rendered_body,
            )
        except DeliveryError as exc:
            db.add(
                DeliveryAttempt(
                    notification_id=notification.id,
                    attempt_no=attempt_no,
                    outcome=AttemptOutcome.failure,
                    error=str(exc)[:300],
                    backoff_seconds=backoff,
                )
            )
            db.commit()
            continue
        db.add(
            DeliveryAttempt(
                notification_id=notification.id,
                attempt_no=attempt_no,
                outcome=AttemptOutcome.success,
                error=None,
                backoff_seconds=0,
            )
        )
        notification.status = NotificationStatus.sent
        notification.sent_at = datetime.now(UTC)
        db.commit()
        return
    notification.status = NotificationStatus.failed
    db.commit()


def enqueue_notification(
    db: Session,
    sender: Sender,
    *,
    user_id: str,
    template_key: str,
    variables: dict[str, str],
    idempotency_key: str | None,
) -> tuple[Notification, bool]:
    """Create + dispatch a notification. Returns (notification, replayed)."""
    fingerprint = _fingerprint(
        {"user_id": user_id, "template_key": template_key, "variables": variables}
    )
    if idempotency_key is not None:
        existing = db.scalar(
            select(Notification).where(
                Notification.idempotency_key == idempotency_key
            )
        )
        if existing is not None:
            if existing.fingerprint != fingerprint:
                raise NotifyError(
                    409, "idempotency key reused with a different payload"
                )
            return existing, True

    template = get_template_or_404(db, template_key)
    if not template.is_active:
        raise NotifyError(409, f"template is inactive: {template_key}")

    required: list[str] = []
    for text in (template.subject, template.body):
        if text is None:
            continue
        for name in extract_variables(text):
            if name not in required:
                required.append(name)
    missing = [name for name in required if name not in variables]
    if missing:
        raise NotifyError(
            422, f"missing template variables: {', '.join(sorted(missing))}"
        )

    notification = Notification(
        idempotency_key=idempotency_key,
        fingerprint=fingerprint if idempotency_key is not None else None,
        user_id=user_id,
        template_key=template.key,
        channel=template.channel,
        category=template.category,
        variables=dict(variables),
        rendered_subject=(
            render(template.subject, variables) if template.subject else None
        ),
        rendered_body=render(template.body, variables),
        status=NotificationStatus.queued,
    )
    db.add(notification)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Lost an idempotency race: the unique constraint caught a duplicate.
        if idempotency_key is not None:
            existing = db.scalar(
                select(Notification).where(
                    Notification.idempotency_key == idempotency_key
                )
            )
            if existing is not None and existing.fingerprint == fingerprint:
                return existing, True
        raise NotifyError(409, "conflicting concurrent write") from None
    db.refresh(notification)

    if _is_suppressed(
        db,
        user_id=user_id,
        channel=template.channel,
        category=template.category,
    ):
        notification.status = NotificationStatus.suppressed
        notification.suppress_reason = "preference_opt_out"
        db.commit()
        db.refresh(notification)
        return notification, False

    _dispatch(db, notification, sender)
    db.refresh(notification)
    return notification, False


def get_notification_or_404(db: Session, notification_id: str) -> Notification:
    notification = db.get(Notification, notification_id)
    if notification is None:
        raise NotifyError(404, f"notification not found: {notification_id}")
    return notification


def list_notifications(
    db: Session,
    *,
    user_id: str | None,
    status: NotificationStatus | None,
    limit: int,
) -> list[Notification]:
    stmt = select(Notification).order_by(Notification.created_at.desc())
    if user_id is not None:
        stmt = stmt.where(Notification.user_id == user_id)
    if status is not None:
        stmt = stmt.where(Notification.status == status)
    return list(db.scalars(stmt.limit(limit)).all())


def stats(db: Session) -> dict:
    by_status = {
        row[0].value: row[1]
        for row in db.execute(
            select(Notification.status, func.count())
            .group_by(Notification.status)
        ).all()
    }
    by_channel = {
        row[0].value: row[1]
        for row in db.execute(
            select(Notification.channel, func.count())
            .group_by(Notification.channel)
        ).all()
    }
    total_attempts = db.scalar(select(func.count()).select_from(DeliveryAttempt))
    failed_attempts = db.scalar(
        select(func.count())
        .select_from(DeliveryAttempt)
        .where(DeliveryAttempt.outcome == AttemptOutcome.failure)
    )
    return {
        "by_status": by_status,
        "by_channel": by_channel,
        "total_attempts": total_attempts or 0,
        "failed_attempts": failed_attempts or 0,
    }
