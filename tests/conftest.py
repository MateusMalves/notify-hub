from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db, make_engine
from app.main import create_app
from app.models import Channel
from app.senders import DeliveryError
from app.services import process_due_notifications


class ScriptedSender:
    """Fails the first `fail_times` sends, then succeeds."""

    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls = 0
        self.idempotency_keys: list[str | None] = []
        self.fencing_tokens: list[int | None] = []

    def send(
        self,
        *,
        channel: Channel,
        user_id: str,
        subject: str | None,
        body: str,
        idempotency_key: str | None = None,
        fencing_token: int | None = None,
    ) -> None:
        self.calls += 1
        self.idempotency_keys.append(idempotency_key)
        self.fencing_tokens.append(fencing_token)
        if self.calls <= self.fail_times:
            raise DeliveryError("scripted provider failure")


@pytest.fixture()
def make_client():
    """Factory: build a TestClient, optionally with a scripted sender."""
    engines = []

    def _make(sender=None):
        from sqlalchemy import create_engine

        engine = create_engine(
            "sqlite://",
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
        engines.append(engine)
        Base.metadata.create_all(engine)
        testing_session = sessionmaker(
            bind=engine, autoflush=False, expire_on_commit=False
        )

        def override_get_db():
            db = testing_session()
            try:
                yield db
            finally:
                db.close()

        app = create_app()
        app.dependency_overrides[get_db] = override_get_db
        client = TestClient(app)
        # Tests drive delivery explicitly through the worker path:
        # enqueue is asynchronous and never sends inside the request.
        client.session_factory = testing_session
        client.sender = sender or ScriptedSender()
        return client

    yield _make
    for engine in engines:
        Base.metadata.drop_all(engine)


@pytest.fixture()
def client(make_client):
    with make_client() as test_client:
        yield test_client


@pytest.fixture()
def auth_headers() -> dict:
    return {"X-API-Key": settings.api_key}


@pytest.fixture()
def templates(client, auth_headers) -> dict:
    created = {}
    for key, channel, category, subject, body in [
        (
            "order_shipped",
            "email",
            "transactional",
            "Your order {order_id} shipped",
            "Hi {name}, order {order_id} is on its way.",
        ),
        (
            "promo_weekend",
            "push",
            "marketing",
            None,
            "Weekend sale, {name}: {discount} off.",
        ),
    ]:
        resp = client.post(
            "/templates",
            headers=auth_headers,
            json={
                "key": key,
                "channel": channel,
                "category": category,
                "subject": subject,
                "body": body,
            },
        )
        assert resp.status_code == 201, resp.text
        created[key] = resp.json()
    return created


def notify(client, auth_headers, *, user_id="ana", template_key="order_shipped",
           variables=None, key=None):
    headers = dict(auth_headers)
    if key is not None:
        headers["Idempotency-Key"] = key
    return client.post(
        "/notifications",
        headers=headers,
        json={
            "user_id": user_id,
            "template_key": template_key,
            "variables": variables
            or {"name": "Ana", "order_id": "A-1042"},
        },
    )


def run_worker(client, *, sender=None, now=None, worker_id="test-worker"):
    """One worker pass over due notifications; returns attempts made."""
    db = client.session_factory()
    try:
        return process_due_notifications(
            db, sender or client.sender, worker_id=worker_id, now=now
        )
    finally:
        db.close()


@pytest.fixture()
def file_db(tmp_path):
    """File-backed SQLite (WAL) + session factory for real races.

    In-memory StaticPool shares one connection, which would hide the
    concurrency these tests exist to exercise.
    """
    engine = make_engine(f"sqlite:///{tmp_path}/notify-test.db")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    yield factory
    engine.dispose()
