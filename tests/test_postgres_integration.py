"""Real-PostgreSQL integration tests.

Gated on TEST_DATABASE_URL, or DATABASE_URL when it points at
PostgreSQL (which is how CI runs: alembic upgrade head against
Postgres 16, then pytest). Locally without either, these skip.
They exercise what SQLite cannot prove: concurrent idempotency on
the real unique constraint, transactional behaviour and persisted
attempts/claims on PostgreSQL types.
"""

import os
import threading
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from app.db import Base, make_engine
from app.models import (
    Category,
    Channel,
    DeliveryAttempt,
    Notification,
    NotificationStatus,
    NotificationTemplate,
    UserPreference,
)
from app.services import (
    NotifyError,
    create_template,
    enqueue_notification,
    process_due_notifications,
    upsert_preference,
)
from tests.conftest import ScriptedSender


def _postgres_url() -> str | None:
    for var in ("TEST_DATABASE_URL", "DATABASE_URL"):
        url = os.getenv(var, "")
        if url.startswith(("postgresql://", "postgresql+")):
            return url
    return None


pytestmark = pytest.mark.postgres


@pytest.fixture()
def pg_factory():
    url = _postgres_url()
    if url is None:
        pytest.skip("no PostgreSQL TEST_DATABASE_URL/DATABASE_URL")
    engine = make_engine(url)
    # CI migrates with Alembic first; create_all is a no-op there and
    # makes a bare local PostgreSQL usable too.
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)

    def clean():
        db = factory()
        try:
            for model in (
                DeliveryAttempt, Notification, UserPreference,
                NotificationTemplate,
            ):
                db.execute(delete(model))
            db.commit()
        finally:
            db.close()

    clean()
    yield factory
    clean()
    engine.dispose()


def _template(factory):
    db = factory()
    try:
        create_template(
            db, key="welcome", channel=Channel.email,
            category=Category.transactional, subject=None, body="Hi {name}",
        )
    finally:
        db.close()


def test_postgres_concurrent_idempotency(pg_factory):
    _template(pg_factory)
    barrier = threading.Barrier(4)
    results, errors = [], []

    def enqueue():
        db = pg_factory()
        try:
            barrier.wait(timeout=10)
            notification, replayed = enqueue_notification(
                db, user_id="ana", template_key="welcome",
                variables={"name": "Ana"}, idempotency_key="pg-race",
            )
            results.append((notification.id, replayed))
        except Exception as exc:
            errors.append(exc)
        finally:
            db.close()

    threads = [threading.Thread(target=enqueue) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert errors == []
    assert len({r[0] for r in results}) == 1
    assert sorted(r[1] for r in results) == [False, True, True, True]
    db = pg_factory()
    try:
        assert db.scalar(select(func.count()).select_from(Notification)) == 1
    finally:
        db.close()


def test_postgres_constraints_and_races(pg_factory):
    _template(pg_factory)
    db = pg_factory()
    try:
        # Duplicate template key: domain 409, not an unhandled 500.
        with pytest.raises(NotifyError) as excinfo:
            create_template(
                db, key="welcome", channel=Channel.sms,
                category=Category.marketing, subject=None, body="dup",
            )
        assert excinfo.value.status_code == 409
        # Raw unique constraint really exists in PostgreSQL.
        db.add(NotificationTemplate(
            key="welcome", channel=Channel.sms,
            category=Category.marketing, subject=None, body="dup",
        ))
        with pytest.raises(IntegrityError):
            db.commit()
        db.rollback()
        # Preference upsert updates the same row.
        first = upsert_preference(
            db, user_id="ana", channel=Channel.push,
            category=Category.marketing, enabled=False,
        )
        second = upsert_preference(
            db, user_id="ana", channel=Channel.push,
            category=Category.marketing, enabled=True,
        )
        assert first.id == second.id
        assert second.enabled is True
        # Transactional rollback leaves nothing behind.
        db.add(UserPreference(
            user_id="ghost", channel=Channel.email,
            category=Category.marketing, enabled=True,
        ))
        db.rollback()
        assert db.scalar(
            select(func.count()).select_from(UserPreference)
            .where(UserPreference.user_id == "ghost")
        ) == 0
    finally:
        db.close()


def test_postgres_attempts_and_claim_persist(pg_factory):
    _template(pg_factory)
    db = pg_factory()
    try:
        notification, _ = enqueue_notification(
            db, user_id="ana", template_key="welcome",
            variables={"name": "Ana"}, idempotency_key="pg-attempts",
        )
        notification_id = notification.id
        sender = ScriptedSender(fail_times=1)
        now = datetime.now(UTC)
        assert process_due_notifications(
            db, sender, worker_id="pg-w1", now=now
        ) == 1
        db.expire_all()
        row = db.get(Notification, notification_id)
        assert row.status is NotificationStatus.queued
        assert row.next_attempt_at == now + timedelta(seconds=1)
        assert row.claim_token is None
        assert len(row.attempts) == 1
        assert row.attempts[0].outcome.value == "failure"

        assert process_due_notifications(
            db, sender, worker_id="pg-w2", now=now + timedelta(seconds=1)
        ) == 1
        db.expire_all()
        row = db.get(Notification, notification_id)
        assert row.status is NotificationStatus.sent
        assert row.sent_at is not None
        assert [a.attempt_no for a in row.attempts] == [1, 2]
        assert sender.calls == 2
    finally:
        db.close()
