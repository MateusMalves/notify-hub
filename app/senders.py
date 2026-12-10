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
    ) -> None:
        """Deliver one rendered message or raise DeliveryError."""
        ...


class SimulatedSender:
    """Demo sender: succeeds for everyone except NOTIFY_FAIL_USER_IDS.

    No real email/SMS/push is sent. Swap this for an SMTP/SNS/Twilio-backed
    implementation behind the same Sender protocol in production.
    """

    def send(
        self,
        *,
        channel: Channel,
        user_id: str,
        subject: str | None,
        body: str,
    ) -> None:
        if user_id in settings.fail_user_ids:
            raise DeliveryError(f"simulated provider rejection for user {user_id}")


def get_sender() -> Sender:
    return SimulatedSender()
