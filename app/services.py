from __future__ import annotations

import hashlib
import json
import threading
import uuid
from collections.abc import Callable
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
) -> list[tuple[str, str, int]]:
    """Atomically claim due notifications.

    Returns (id, claim_token, claim_generation) triples. The generation
    is a monotonic fencing token incremented on every claim.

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
    claimed: list[tuple[str, str, int]] = []
    for notification_id in candidate_ids:
        token = uuid.uuid4().hex
        result = db.execute(
            update(Notification)
            .where(Notification.id == notification_id, *_due_condition(now))
            .values(
                claim_token=token,
                claimed_by=worker_id,
                claim_expires_at=now + timedelta(seconds=lease_seconds),
                claim_generation=Notification.claim_generation + 1,
            )
        )
        if result.rowcount == 1:
            generation = db.scalar(
                select(Notification.claim_generation).where(
                    Notification.id == notification_id
                )
            )
            claimed.append((notification_id, token, generation or 0))
    db.commit()
    return claimed


def renew_claim(
    db: Session,
    *,
    notification_id: str,
    claim_token: str,
    claim_generation: int | None = None,
    lease_seconds: float | None = None,
    now: datetime | None = None,
) -> bool:
    """Atomically verify ownership AND extend the lease.

    This is the fencing check run immediately before the external send
    (and by the heartbeat during it): it only succeeds while the token
    (and generation, when given) still own the row and the lease has
    not expired. A worker that lost possession — lease expired, row
    reclaimed by someone else — gets False and must not send.
    """
    now = now or datetime.now(UTC)
    conditions = [
        Notification.id == notification_id,
        Notification.claim_token == claim_token,
        Notification.status == NotificationStatus.queued,
        Notification.claim_expires_at.is_not(None),
        Notification.claim_expires_at > now,
    ]
    if claim_generation is not None:
        conditions.append(
            Notification.claim_generation == claim_generation
        )
    # Without an explicit lease this is a pure ownership check (expiry
    # unchanged); with one it also extends the lease from ``now``.
    new_expiry = (
        now + timedelta(seconds=lease_seconds)
        if lease_seconds is not None
        else Notification.claim_expires_at
    )
    result = db.execute(
        update(Notification)
        .where(*conditions)
        .values(claim_expires_at=new_expiry)
    )
    db.commit()
    return result.rowcount == 1


def process_claimed(
    db: Session,
    sender: Sender,
    *,
    notification_id: str,
    claim_token: str,
    claim_generation: int | None = None,
    lease_seconds: float | None = None,
    session_factory: Callable[[], Session] | None = None,
    heartbeat_seconds: float | None = None,
    now: datetime | None = None,
) -> bool:
    """Run ONE delivery attempt for a claimed notification.

    Ownership is fenced at three points, because preventing two workers
    from writing the database does not by itself stop an external send:

    1. Immediately before calling the sender, ``renew_claim`` atomically
       re-verifies token + generation + unexpired lease and extends the
       lease. A worker whose lease already expired (even if nobody has
       reclaimed the row yet) or who was superseded aborts WITHOUT
       calling the sender.
    2. During a long send, a heartbeat thread renews the lease (when a
       ``session_factory`` is given, as the worker does), so a slow but
       alive sender does not lose ownership mid-flight. The lease is
       also configured to outlive the sender timeout budget.
    3. Finalizing is a conditional UPDATE on token + generation with
       the lease still valid, plus the attempt insert in one
       transaction, so an owner superseded mid-send cannot overwrite
       the new owner's state or record a competing attempt.

    The sender receives a stable ``idempotency_key`` (the notification
    id) and the monotonic ``fencing_token`` (claim generation): a
    provider honoring either can dedupe/reject the duplicate that the
    remaining ambiguous window (lease lost between the pre-send check
    and the provider accepting) could otherwise produce. Without
    provider support the external guarantee is at-least-once.

    Returns False (doing nothing, or discarding the outcome) if the
    claim is no longer ours.
    """
    injected_now = now
    now = now or datetime.now(UTC)
    lease = lease_seconds  # None: verify ownership, do not extend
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
    if claim_generation is None:
        claim_generation = notification.claim_generation
    last_attempt_no = db.scalar(
        select(func.max(DeliveryAttempt.attempt_no)).where(
            DeliveryAttempt.notification_id == notification_id
        )
    )
    attempt_no = (last_attempt_no or 0) + 1
    channel, user_id = notification.channel, notification.user_id
    subject, body = notification.rendered_subject, notification.rendered_body
    db.rollback()  # release the read transaction before calling out

    # Fencing check immediately before the external effect.
    if not renew_claim(
        db,
        notification_id=notification_id,
        claim_token=claim_token,
        claim_generation=claim_generation,
        lease_seconds=lease,
        now=now,
    ):
        return False

    stop_heartbeat = threading.Event()
    heartbeat = None
    if session_factory is not None and injected_now is None and lease:
        interval = heartbeat_seconds or max(lease / 3, 0.05)

        def _heartbeat() -> None:
            while not stop_heartbeat.wait(interval):
                hb_db = session_factory()
                try:
                    if not renew_claim(
                        hb_db,
                        notification_id=notification_id,
                        claim_token=claim_token,
                        claim_generation=claim_generation,
                        lease_seconds=lease,
                    ):
                        return  # possession lost; finalize will reject
                except Exception:
                    hb_db.rollback()
                finally:
                    hb_db.close()

        heartbeat = threading.Thread(target=_heartbeat, daemon=True)
        heartbeat.start()

    error: str | None = None
    try:
        sender.send(
            channel=channel,
            user_id=user_id,
            subject=subject,
            body=body,
            idempotency_key=notification_id,
            fencing_token=claim_generation,
        )
    except DeliveryError as exc:
        error = str(exc)[:300]
    except Exception as exc:  # unexpected provider failure: retryable
        error = f"{type(exc).__name__}: {exc}"[:300]
    finally:
        stop_heartbeat.set()
        if heartbeat is not None:
            heartbeat.join(timeout=5)

    # With an injected clock the whole attempt is deterministic; with a
    # real clock the lease must still be valid at finalize time.
    finalize_now = injected_now or datetime.now(UTC)
    exhausted = attempt_no >= settings.max_attempts
    backoff = 0 if (error is None or exhausted) else 2 ** (attempt_no - 1)
    if error is None:
        values = {
            "status": NotificationStatus.sent,
            "sent_at": finalize_now,
            "next_attempt_at": None,
        }
    elif exhausted:
        values = {"status": NotificationStatus.failed, "next_attempt_at": None}
    else:
        values = {
            "status": NotificationStatus.queued,
            "next_attempt_at": finalize_now + timedelta(seconds=backoff),
        }
    values.update(
        {"claim_token": None, "claimed_by": None, "claim_expires_at": None}
    )
    result = db.execute(
        update(Notification)
        .where(
            Notification.id == notification_id,
            Notification.claim_token == claim_token,
            Notification.claim_generation == claim_generation,
            Notification.status == NotificationStatus.queued,
            Notification.claim_expires_at.is_not(None),
            Notification.claim_expires_at > finalize_now,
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
    lease_seconds: float = 30,
    session_factory: Callable[[], Session] | None = None,
    now: datetime | None = None,
) -> int:
    """Claim a batch of due notifications and attempt each once.

    Items later in the batch re-verify ownership immediately before
    their send, so a batch that outlives its lease aborts the stale
    items instead of sending them after another worker reclaimed them.
    """
    claimed = claim_due_notifications(
        db, worker_id=worker_id, limit=limit,
        lease_seconds=lease_seconds, now=now,
    )
    processed = 0
    for notification_id, token, generation in claimed:
        if process_claimed(
            db, sender, notification_id=notification_id,
            claim_token=token, claim_generation=generation,
            lease_seconds=lease_seconds,
            session_factory=session_factory, now=now,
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
