from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select, update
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
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Lost a create race: the unique constraint caught the duplicate.
        # Reread the winner and report a domain conflict, never a 500.
        winner = db.scalar(
            select(NotificationTemplate).where(NotificationTemplate.key == key)
        )
        if winner is not None:
            raise NotifyError(
                409, f"template key already exists: {key}"
            ) from None
        raise NotifyError(409, "conflicting concurrent write") from None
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
    def _find() -> UserPreference | None:
        return db.scalar(
            select(UserPreference).where(
                UserPreference.user_id == user_id,
                UserPreference.channel == channel,
                UserPreference.category == category,
            )
        )

    pref = _find()
    if pref is None:
        pref = UserPreference(
            user_id=user_id, channel=channel, category=category, enabled=enabled
        )
        db.add(pref)
    else:
        pref.enabled = enabled
        pref.updated_at = datetime.now(UTC)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        # Lost an insert race: update the winner's row instead of 500ing.
        winner = _find()
        if winner is None:
            raise NotifyError(409, "conflicting concurrent write") from None
        winner.enabled = enabled
        winner.updated_at = datetime.now(UTC)
        db.commit()
        pref = winner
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


def _due_condition(now: datetime):
    """Queued, backoff elapsed, and unclaimed or lease expired."""
    return (
        Notification.status == NotificationStatus.queued,
        or_(
            Notification.next_attempt_at.is_(None),
            Notification.next_attempt_at <= now,
        ),
        or_(
            Notification.claim_expires_at.is_(None),
            Notification.claim_expires_at <= now,
        ),
    )


def claim_due_notifications(
    db: Session,
    *,
    worker_id: str,
    limit: int = 20,
    lease_seconds: int = 30,
    now: datetime | None = None,
) -> list[tuple[str, str]]:
    """Atomically claim due notifications; returns (id, claim_token) pairs.

    The claim is a conditional UPDATE re-checking due/lease state, so
    two workers racing the same row produce exactly one winner on both
    PostgreSQL and SQLite. Rows whose worker died mid-flight become
    claimable again when the lease expires — that is the recovery path
    for notifications stuck in ``queued``.
    """
    now = now or datetime.now(UTC)
    candidate_ids = list(
        db.scalars(
            select(Notification.id)
            .where(*_due_condition(now))
            .order_by(Notification.next_attempt_at, Notification.created_at)
            .limit(limit)
        ).all()
    )
    claimed: list[tuple[str, str]] = []
    for notification_id in candidate_ids:
        token = uuid.uuid4().hex
        result = db.execute(
            update(Notification)
            .where(Notification.id == notification_id, *_due_condition(now))
            .values(
                claim_token=token,
                claimed_by=worker_id,
                claim_expires_at=now + timedelta(seconds=lease_seconds),
            )
        )
        if result.rowcount == 1:
            claimed.append((notification_id, token))
    db.commit()
    return claimed


def process_claimed(
    db: Session,
    sender: Sender,
    *,
    notification_id: str,
    claim_token: str,
    now: datetime | None = None,
) -> bool:
    """Run ONE delivery attempt for a claimed notification.

    Returns False (doing nothing) if the claim is no longer ours.
    The sender is called outside any transaction; finalizing is a
    conditional UPDATE on the claim token plus the attempt insert in
    one transaction, so a worker whose lease expired mid-send cannot
    overwrite the new owner's state. On failure the next attempt is
    scheduled at ``now + backoff`` and the row returns to the pool.
    """
    now = now or datetime.now(UTC)
    notification = db.scalar(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.claim_token == claim_token,
            Notification.status == NotificationStatus.queued,
        )
    )
    if notification is None:
        db.rollback()
        return False
    last_attempt_no = db.scalar(
        select(func.max(DeliveryAttempt.attempt_no)).where(
            DeliveryAttempt.notification_id == notification_id
        )
    )
    attempt_no = (last_attempt_no or 0) + 1
    channel, user_id = notification.channel, notification.user_id
    subject, body = notification.rendered_subject, notification.rendered_body
    db.rollback()  # release the read transaction before calling out

    error: str | None = None
    try:
        sender.send(
            channel=channel,
            user_id=user_id,
            subject=subject,
            body=body,
            idempotency_key=notification_id,
        )
    except DeliveryError as exc:
        error = str(exc)[:300]
    except Exception as exc:  # unexpected provider failure: retryable
        error = f"{type(exc).__name__}: {exc}"[:300]

    exhausted = attempt_no >= settings.max_attempts
    backoff = 0 if (error is None or exhausted) else 2 ** (attempt_no - 1)
    if error is None:
        values = {
            "status": NotificationStatus.sent,
            "sent_at": now,
            "next_attempt_at": None,
        }
    elif exhausted:
        values = {"status": NotificationStatus.failed, "next_attempt_at": None}
    else:
        values = {
            "status": NotificationStatus.queued,
            "next_attempt_at": now + timedelta(seconds=backoff),
        }
    values.update(
        {"claim_token": None, "claimed_by": None, "claim_expires_at": None}
    )
    result = db.execute(
        update(Notification)
        .where(
            Notification.id == notification_id,
            Notification.claim_token == claim_token,
            Notification.status == NotificationStatus.queued,
        )
        .values(**values)
    )
    if result.rowcount != 1:
        # Lease was lost while sending; the new owner owns the outcome.
        db.rollback()
        return False
    db.add(
        DeliveryAttempt(
            notification_id=notification_id,
            attempt_no=attempt_no,
            outcome=(
                AttemptOutcome.success if error is None
                else AttemptOutcome.failure
            ),
            error=error,
            backoff_seconds=backoff,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        # Another worker already recorded this attempt number.
        db.rollback()
        return False
    return True


def process_due_notifications(
    db: Session,
    sender: Sender,
    *,
    worker_id: str = "worker",
    limit: int = 20,
    lease_seconds: int = 30,
    now: datetime | None = None,
) -> int:
    """Claim a batch of due notifications and attempt each once."""
    claimed = claim_due_notifications(
        db, worker_id=worker_id, limit=limit,
        lease_seconds=lease_seconds, now=now,
    )
    processed = 0
    for notification_id, token in claimed:
        if process_claimed(
            db, sender, notification_id=notification_id,
            claim_token=token, now=now,
        ):
            processed += 1
    return processed


def enqueue_notification(
    db: Session,
    *,
    user_id: str,
    template_key: str,
    variables: dict[str, str],
    idempotency_key: str | None,
) -> tuple[Notification, bool]:
    """Persist a queued notification. Returns (notification, replayed).

    Delivery is NOT attempted here: the autonomous worker
    (``python -m app.worker``) claims due rows and retries with
    backoff, so provider latency never blocks the HTTP request.
    """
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
        next_attempt_at=datetime.now(UTC),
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
        notification.next_attempt_at = None
        db.commit()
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
