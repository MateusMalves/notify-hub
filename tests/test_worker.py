import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import Category, Channel, Notification, NotificationStatus
from app.senders import DeliveryError
from app.services import (
    claim_due_notifications,
    create_template,
    enqueue_notification,
    process_claimed,
    process_due_notifications,
)
from app.worker import run_worker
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


def test_two_workers_claim_exactly_once(file_db):
    notification_id = _queued(file_db)
    now = datetime.now(UTC)
    barrier = threading.Barrier(2)
    results = {}

    def claim(name):
        db = file_db()
        try:
            barrier.wait(timeout=10)
            results[name] = claim_due_notifications(
                db, worker_id=name, now=now
            )
        finally:
            db.close()

    threads = [threading.Thread(target=claim, args=(n,)) for n in ("w1", "w2")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)
    claimed = [c for batch in results.values() for c in batch]
    assert [c[0] for c in claimed] == [notification_id]


def test_abandoned_claim_recovered_after_lease_expiry(file_db):
    notification_id = _queued(file_db)
    now = datetime.now(UTC)
    db = file_db()
    try:
        # Worker A claims then "crashes": never processes.
        claimed = claim_due_notifications(
            db, worker_id="dead", lease_seconds=30, now=now
        )
        assert [c[0] for c in claimed] == [notification_id]
        sender = ScriptedSender()
        # Lease still valid: worker B must not touch it.
        assert process_due_notifications(
            db, sender, worker_id="b", now=now + timedelta(seconds=29)
        ) == 0
        assert sender.calls == 0
        # Lease expired: recovered and delivered exactly once.
        assert process_due_notifications(
            db, sender, worker_id="b", now=now + timedelta(seconds=31)
        ) == 1
        assert sender.calls == 1
        # The dead worker's late finalize is rejected by the token check.
        assert process_claimed(
            db, sender, notification_id=notification_id,
            claim_token=claimed[0][1], now=now + timedelta(seconds=32),
        ) is False
        assert sender.calls == 1
    finally:
        db.close()
    final = _get(file_db, notification_id)
    assert final.status is NotificationStatus.sent
    assert final.claim_token is None


def test_crash_during_send_leaves_claim_for_recovery(file_db):
    notification_id = _queued(file_db)
    now = datetime.now(UTC)

    class CrashingSender:
        def send(self, **kwargs):
            raise KeyboardInterrupt  # BaseException: process "dies"

    db = file_db()
    try:
        claimed = claim_due_notifications(
            db, worker_id="a", lease_seconds=10, now=now
        )
        with pytest.raises(KeyboardInterrupt):
            process_claimed(
                db, CrashingSender(), notification_id=notification_id,
                claim_token=claimed[0][1], now=now,
            )
        sender = ScriptedSender()
        assert process_due_notifications(
            db, sender, worker_id="b", now=now + timedelta(seconds=11)
        ) == 1
        assert sender.calls == 1
    finally:
        db.close()
    assert _get(file_db, notification_id).status is NotificationStatus.sent


def test_unexpected_sender_error_is_retryable_attempt(file_db):
    notification_id = _queued(file_db)
    now = datetime.now(UTC)

    class BoomSender:
        def send(self, **kwargs):
            raise RuntimeError("provider exploded")

    db = file_db()
    try:
        assert process_due_notifications(
            db, BoomSender(), worker_id="a", now=now
        ) == 1
        n = db.get(Notification, notification_id)
        assert n.status is NotificationStatus.queued
        assert n.next_attempt_at == now + timedelta(seconds=1)
        assert n.claim_token is None
        assert len(n.attempts) == 1
        assert "RuntimeError" in n.attempts[0].error
    finally:
        db.close()


def test_worker_loop_processes_and_stops(file_db):
    notification_id = _queued(file_db)
    sender = ScriptedSender()
    total = run_worker(
        session_factory=file_db, sender=sender, worker_id="loop",
        poll_seconds=0.01, max_cycles=2,
    )
    assert total == 1
    assert sender.calls == 1
    assert _get(file_db, notification_id).status is NotificationStatus.sent

    stop = threading.Event()
    stop.set()
    assert run_worker(
        session_factory=file_db, sender=sender, stop_event=stop,
        poll_seconds=0.01,
    ) == 0


def test_worker_loop_survives_cycle_error(file_db):
    _queued(file_db)
    calls = {"n": 0}

    def flaky_factory():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return file_db()

    sender = ScriptedSender()
    total = run_worker(
        session_factory=flaky_factory, sender=sender,
        poll_seconds=0.01, max_cycles=2,
    )
    assert total == 1
    assert sender.calls == 1


def test_delivery_error_type_still_recorded(file_db):
    notification_id = _queued(file_db)

    class RejectingSender:
        def send(self, **kwargs):
            raise DeliveryError("mailbox full")

    db = file_db()
    try:
        assert process_due_notifications(
            db, RejectingSender(), worker_id="a"
        ) == 1
        n = db.get(Notification, notification_id)
        assert n.attempts[0].error == "mailbox full"
    finally:
        db.close()
