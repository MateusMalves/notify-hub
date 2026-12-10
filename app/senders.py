from __future__ import annotations

from typing import Protocol

from app.config import settings
from app.models import Channel


class DeliveryError(RuntimeError):
    """Raised by a sender when the provider rejects the message."""


class Sender(Protocol):
    def send(
        self,
        *,
        channel: Channel,
        user_id: str,
        subject: str | None,
        body: str,
        idempotency_key: str | None = None,
    ) -> None:
        """Deliver one rendered message or raise DeliveryError.

        ``idempotency_key`` is stable per notification (its id): a
        provider that dedupes on it makes a retry after an ambiguous
        failure (sent, but the result was never recorded) safe.
        """
        ...


class SimulatedSender:
    """Demo sender: succeeds for everyone except NOTIFY_FAIL_USER_IDS.

    No real email/SMS/push is sent. Swap this for an SMTP/SNS/Twilio-backed
    implementation behind the same Sender protocol in production.
    Successful idempotency keys are remembered so a reclaimed retry
    does not deliver twice within this process.
    """

    def __init__(self) -> None:
        self._delivered_keys: set[str] = set()

    def send(
        self,
        *,
        channel: Channel,
        user_id: str,
        subject: str | None,
        body: str,
        idempotency_key: str | None = None,
    ) -> None:
        if idempotency_key is not None and idempotency_key in self._delivered_keys:
            return
        if user_id in settings.fail_user_ids:
            raise DeliveryError(f"simulated provider rejection for user {user_id}")
        if idempotency_key is not None:
            self._delivered_keys.add(idempotency_key)


def get_sender() -> Sender:
    return SimulatedSender()
