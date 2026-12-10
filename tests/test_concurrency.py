import threading

from sqlalchemy import func, select

from app.models import (
    Category,
    Channel,
    Notification,
    NotificationTemplate,
    UserPreference,
)
from app.services import (
    NotifyError,
    create_template,
    enqueue_notification,
    upsert_preference,
)


def _race(fn, count=2):
    barrier = threading.Barrier(count)
    results, errors = [], []

    def run(i):
        try:
            barrier.wait(timeout=10)
            results.append(fn(i))
        except Exception as exc:  # collected for assertions
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    return results, errors


def test_concurrent_template_create_one_wins_other_409(file_db):
    def create(_i):
        db = file_db()
        try:
            return create_template(
                db, key="welcome", channel=Channel.email,
                category=Category.transactional, subject=None,
                body="Hi {name}",
            ).key
        finally:
            db.close()

    results, errors = _race(create, count=4)
    assert results == ["welcome"]
    assert len(errors) == 3
    assert all(
        isinstance(e, NotifyError) and e.status_code == 409 for e in errors
    )
    db = file_db()
    try:
        assert db.scalar(
            select(func.count()).select_from(NotificationTemplate)
        ) == 1
    finally:
        db.close()


def test_concurrent_preference_upsert_updates_winner(file_db):
    def upsert(i):
        db = file_db()
        try:
            pref = upsert_preference(
                db, user_id="ana", channel=Channel.push,
                category=Category.marketing, enabled=bool(i % 2),
            )
            return pref.id
        finally:
            db.close()

    results, errors = _race(upsert, count=4)
    assert errors == []
    assert len(set(results)) == 1
    db = file_db()
    try:
        assert db.scalar(
            select(func.count()).select_from(UserPreference)
        ) == 1
    finally:
        db.close()


def test_concurrent_idempotent_enqueue_single_row(file_db):
    db = file_db()
    try:
        create_template(
            db, key="welcome", channel=Channel.email,
            category=Category.transactional, subject=None, body="Hi {name}",
        )
    finally:
        db.close()

    def enqueue(_i):
        db = file_db()
        try:
            notification, replayed = enqueue_notification(
                db, user_id="ana", template_key="welcome",
                variables={"name": "Ana"}, idempotency_key="req-race",
            )
            return notification.id, replayed
        finally:
            db.close()

    results, errors = _race(enqueue, count=4)
    assert errors == []
    assert len({r[0] for r in results}) == 1
    assert sorted(r[1] for r in results) == [False, True, True, True]
    db = file_db()
    try:
        assert db.scalar(select(func.count()).select_from(Notification)) == 1
    finally:
        db.close()
