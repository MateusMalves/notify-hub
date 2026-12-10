"""Seed demo templates, one opt-out preference and sample notifications.

Usage: python -m scripts.seed   (run after `alembic upgrade head`)
"""

from __future__ import annotations

from app.db import SessionLocal
from app.models import Category, Channel
from app.senders import get_sender
from app.services import (
    create_template,
    enqueue_notification,
    process_due_notifications,
    upsert_preference,
)


def main() -> None:
    db = SessionLocal()
    try:
        create_template(
            db,
            key="order_shipped",
            channel=Channel.email,
            category=Category.transactional,
            subject="Your order {order_id} shipped",
            body="Hi {name}, order {order_id} is on its way. Track: {tracking_url}",
        )
        create_template(
            db,
            key="promo_weekend",
            channel=Channel.push,
            category=Category.marketing,
            subject=None,
            body="Weekend sale, {name}: {discount} off everything.",
        )
        upsert_preference(
            db,
            user_id="ana",
            channel=Channel.push,
            category=Category.marketing,
            enabled=False,
        )
        sent, _ = enqueue_notification(
            db,
            user_id="ana",
            template_key="order_shipped",
            variables={
                "name": "Ana",
                "order_id": "A-1042",
                "tracking_url": "https://example.invalid/track/A-1042",
            },
            idempotency_key="seed-order-shipped-1",
        )
        suppressed, _ = enqueue_notification(
            db,
            user_id="ana",
            template_key="promo_weekend",
            variables={"name": "Ana", "discount": "30%"},
            idempotency_key="seed-promo-1",
        )
        # One explicit worker pass so the demo shows a delivered row;
        # in deployment `python -m app.worker` does this continuously.
        process_due_notifications(db, get_sender(), worker_id="seed")
        db.refresh(sent)
        print(f"transactional -> {sent.status.value}: {sent.rendered_body}")
        print(f"marketing     -> {suppressed.status.value} "
              f"({suppressed.suppress_reason})")
    finally:
        db.close()


if __name__ == "__main__":
    main()
