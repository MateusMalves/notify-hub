from __future__ import annotations

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import settings
from app.db import Base, get_db
from app.main import create_app
from app.models import Channel
from app.senders import DeliveryError, get_sender


class ScriptedSender:
    """Fails the first `fail_times` sends, then succeeds."""

    def __init__(self, fail_times: int = 0) -> None:
        self.fail_times = fail_times
        self.calls = 0

    def send(
        self,
        *,
        channel: Channel,
        user_id: str,
        subject: str | None,
        body: str,
    ) -> None:
        self.calls += 1
        if self.calls <= self.fail_times:
            raise DeliveryError("scripted provider failure")


@pytest.fixture()
def make_client():
    """Factory: build a TestClient, optionally with a scripted sender."""
    engines = []

    def _make(sender=None):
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
        if sender is not None:
            app.dependency_overrides[get_sender] = lambda: sender
        return TestClient(app)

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
