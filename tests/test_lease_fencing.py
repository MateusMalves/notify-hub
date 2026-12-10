"""Lease fencing around the EXTERNAL send, not just database writes.

The failure mode: worker A's lease expires while it is slow, worker B
reclaims and delivers, then A wakes up and delivers a second copy.
Preventing A from updating the row is not enough; A must not send at
all once possession is lost, and the provider must be able to dedupe
the residual ambiguous window via idempotency key + fencing token.
"""

import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models import (
    Category,
    Channel,
    DeliveryAttempt,
    Notification,
    NotificationStatus,
)
from app.senders import DeliveryError, SimulatedSender
from app.services import (
    claim_due_notifications,
    create_template,
    enqueue_notification,
    process_claimed,
    process_due_notifications,
    renew_claim,
)
from tests.conftest import ScriptedSender


def _queued(factory, *, user_id="ana"):
    db = factory()
    try:
        if db.scalar(select(Notification)) is None:
            create_template(
                db, key="welcome", channel=Channel.email,
                category=Category.transactional, subject=None,
                body="Hi {name}",
            )
        notification, _ = enqueue_notification(
            db, user_id=user_id, template_key="welcome",
            variables={"name": "Ana"}, idempotency_key=None,
        )
        return notification.id
    finally:
        db.close()


def _get(factory, notification_id):
    db = factory()
    try:
        n = db.get(Notification, notification_id)
        db.expunge(n)
        return n
    finally:
        db.close()


def test_expired_lease_aborts_before_send_even_if_not_reclaimed(file_db):
    """Lease lapsed, nobody reclaimed yet: old owner must NOT send."""
    notification_id = _queued(file_db)
    now = datetime.now(UTC)
    db = file_db()
    try:
        claimed = claim_due_notifications(
            db, worker_id="slow", lease_seconds=10, now=now
        )
        sender = ScriptedSender()
        assert process_claimed(
            db, sender, notification_id=notification_id,
            claim_token=claimed[0][1], claim_generation=claimed[0][2],
            lease_seconds=10, now=now + timedelta(seconds=11),
        ) is False
        assert sender.calls == 0  # external effect never happened
    finally:
        db.close()
    assert _get(file_db, notification_id).status is NotificationStatus.queued


def test_superseded_owner_never_sends_new_owner_sends_once(file_db):
    notification_id = _queued(file_db)
    now = datetime.now(UTC)
    db = file_db()
    try:
        claim_a = claim_due_notifications(
            db, worker_id="a", lease_seconds=10, now=now
        )
        # Lease expires; B reclaims with a higher fencing generation.
        claim_b = claim_due_notifications(
            db, worker_id="b", lease_seconds=10,
            now=now + timedelta(seconds=11),
        )
        assert claim_b[0][2] > claim_a[0][2]

        sender = ScriptedSender()
        # A wakes up late: possession lost, so no external send at all.
        assert process_claimed(
            db, sender, notification_id=notification_id,
            claim_token=claim_a[0][1], claim_generation=claim_a[0][2],
            lease_seconds=10, now=now + timedelta(seconds=12),
        ) is False
        assert sender.calls == 0
        # Renewal by the stale owner is likewise rejected.
        assert renew_claim(
            db, notification_id=notification_id,
            claim_token=claim_a[0][1], claim_generation=claim_a[0][2],
            lease_seconds=10, now=now + timedelta(seconds=12),
        ) is False

        assert process_claimed(
            db, sender, notification_id=notification_id,
            claim_token=claim_b[0][1], claim_generation=claim_b[0][2],
            lease_seconds=10, now=now + timedelta(seconds=12),
        ) is True
        assert sender.calls == 1
        assert sender.idempotency_keys == [notification_id]
        assert sender.fencing_tokens == [claim_b[0][2]]
    finally:
        db.close()
    assert _get(file_db, notification_id).status is NotificationStatus.sent


def test_lease_lost_mid_send_finalize_rejected_same_idempotency_key(file_db):
    """A is mid-send when its lease expires; B reclaims and delivers.

    A's external call already happened (that window cannot be undone),
    but both calls carry the SAME idempotency key with increasing
    fencing tokens, A's finalize is rejected, and only B's attempt is
    recorded.
    """
    notification_id = _queued(file_db)
    now = datetime.now(UTC)
    provider = SimulatedSender()
    seen = []

    class SlowSender:
        """A's send: while it is 'in flight', B reclaims and delivers."""

        def send(self, **kwargs):
            seen.append(("a", kwargs["idempotency_key"],
                         kwargs["fencing_token"]))
            db_b = file_db()
            try:
                assert process_due_notifications(
                    db_b, provider, worker_id="b", lease_seconds=30,
                    now=now + timedelta(seconds=31),
                ) == 1
            finally:
                db_b.close()
            # A's provider call finally lands, after B's.
            provider.send(**kwargs)
            seen.append(("a-landed", kwargs["idempotency_key"],
                         kwargs["fencing_token"]))

    db = file_db()
    try:
        claim_a = claim_due_notifications(
            db, worker_id="a", lease_seconds=30, now=now
        )
        assert process_claimed(
            db, SlowSender(), notification_id=notification_id,
            claim_token=claim_a[0][1], claim_generation=claim_a[0][2],
            lease_seconds=30, now=now,
        ) is False  # finalize rejected: B owns the outcome
    finally:
        db.close()

    final = _get(file_db, notification_id)
    assert final.status is NotificationStatus.sent
    db = file_db()
    try:
        attempts = db.scalars(
            select(DeliveryAttempt).where(
                DeliveryAttempt.notification_id == notification_id
            )
        ).all()
        assert len(attempts) == 1  # only B recorded an attempt
    finally:
        db.close()
    # Same stable idempotency key on every external call; the simulated
    # provider deduped A's late landing instead of delivering twice.
    assert {key for _, key, _ in seen} == {notification_id}
    assert provider._delivered_keys == {notification_id}


def test_stale_fencing_token_rejected_by_sender(monkeypatch):
    from app import senders as senders_module

    monkeypatch.setattr(
        senders_module.settings, "fail_user_ids", frozenset({"ana"})
    )
    sender = SimulatedSender()
    kwargs = dict(
        channel=Channel.email, user_id="ana", subject=None, body="hi",
        idempotency_key="n-1",
    )
    # Newer claim (gen 2) reaches the provider first and is rejected.
    try:
        sender.send(**kwargs, fencing_token=2)
        raise AssertionError("provider should reject ana")
    except DeliveryError as exc:
        assert "stale" not in str(exc)
    # Stale owner (gen 1) arriving afterwards is fenced out entirely,
    # even though nothing was delivered yet.
    try:
        sender.send(**kwargs, fencing_token=1)
        raise AssertionError("stale fencing token should be rejected")
    except DeliveryError as exc:
        assert "stale fencing token" in str(exc)


def test_heartbeat_keeps_lease_during_long_send(file_db):
    """Send outlives the raw lease; heartbeat renewal keeps ownership."""
    notification_id = _queued(file_db)

    class SlowSender:
        def send(self, **kwargs):
            time.sleep(1.4)

    db = file_db()
    try:
        claimed = claim_due_notifications(
            db, worker_id="a", lease_seconds=1
        )
        assert process_claimed(
            db, SlowSender(), notification_id=notification_id,
            claim_token=claimed[0][1], claim_generation=claimed[0][2],
            lease_seconds=1, session_factory=file_db,
            heartbeat_seconds=0.2,
        ) is True
    finally:
        db.close()
    assert _get(file_db, notification_id).status is NotificationStatus.sent


def test_generation_increments_monotonically_across_retries(file_db):
    notification_id = _queued(file_db)
    now = datetime.now(UTC)
    db = file_db()
    try:
        sender = ScriptedSender(fail_times=1)
        assert process_due_notifications(
            db, sender, worker_id="a", now=now
        ) == 1
        assert process_due_notifications(
            db, sender, worker_id="b", now=now + timedelta(seconds=2)
        ) == 1
        assert sender.fencing_tokens == [1, 2]
        assert sender.idempotency_keys == [notification_id, notification_id]
    finally:
        db.close()
