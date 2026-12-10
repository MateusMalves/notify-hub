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
        fencing_token: int | None = None,
    ) -> None:
        """Deliver one rendered message or raise DeliveryError.

        ``idempotency_key`` is stable per notification (its id): a
        provider that dedupes on it makes a retry after an ambiguous
        failure (sent, but the result was never recorded) safe.

        ``fencing_token`` is the monotonic claim generation. A provider
        that remembers the highest token seen per idempotency key can
        reject a stale owner whose lease expired mid-send and whose
        request arrives after the new owner's. Without provider support
        for either mechanism the external guarantee is at-least-once:
        the database can fence writes, it cannot unsend a message.

        Implementations must give up within
        ``settings.sender_timeout_seconds``; the worker lease is
        configured to outlive that budget and is renewed by heartbeat
        while the send is in flight.
        """
        ...


class SimulatedSender:
    """Demo sender: succeeds for everyone except NOTIFY_FAIL_USER_IDS.

    No real email/SMS/push is sent. Swap this for an SMTP/SNS/Twilio-backed
    implementation behind the same Sender protocol in production.
    Successful idempotency keys are remembered so a reclaimed retry
    does not deliver twice within this process, and the highest fencing
    token per key is remembered so a stale owner arriving after a newer
    claim is rejected instead of delivering a second copy.
    """

    def __init__(self) -> None:
        self._delivered_keys: set[str] = set()
        self._highest_fencing: dict[str, int] = {}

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
        if idempotency_key is not None and idempotency_key in self._delivered_keys:
            return
        if idempotency_key is not None and fencing_token is not None:
            highest = self._highest_fencing.get(idempotency_key)
            if highest is not None and fencing_token < highest:
                raise DeliveryError(
                    "stale fencing token: a newer claim owns this "
                    "notification"
                )
            self._highest_fencing[idempotency_key] = max(
                fencing_token, highest or fencing_token
            )
        if user_id in settings.fail_user_ids:
            raise DeliveryError(f"simulated provider rejection for user {user_id}")
        if idempotency_key is not None:
            self._delivered_keys.add(idempotency_key)


def get_sender() -> Sender:
    return SimulatedSender()
