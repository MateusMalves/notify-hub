"""Autonomous delivery worker: ``python -m app.worker``.

Polls the database for due notifications (status=queued, backoff
elapsed, unclaimed or lease expired), claims them atomically and runs
one delivery attempt each. No Celery/Redis/Kafka: the database row is
the queue, the claim token + lease is the lock, and an expired lease
is how work abandoned by a crashed worker is recovered.

Multiple workers may run concurrently; the conditional-UPDATE claim
guarantees each notification is attempted by one worker at a time.
Ownership is fenced around the external send: re-verified and renewed
immediately before sending, kept alive by heartbeat during a long
send, and required (token + monotonic claim generation + valid lease)
to finalize. The sender gets a stable idempotency key and the fencing
token; without provider support for those, delivery is at-least-once.
SIGTERM/SIGINT stop the loop after the current batch (graceful
shutdown); a hard kill leaves claims that expire and are reclaimed.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import threading
from collections.abc import Callable

from sqlalchemy.orm import Session

from app.config import settings
from app.db import SessionLocal
from app.senders import Sender, get_sender
from app.services import process_due_notifications


def _log(event: str, **fields: object) -> None:
    print(json.dumps({"event": event, **fields}), flush=True)


def run_worker(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    sender: Sender | None = None,
    worker_id: str | None = None,
    poll_seconds: float | None = None,
    batch_size: int | None = None,
    lease_seconds: int | None = None,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
) -> int:
    """Poll/process loop. Returns total attempts processed."""
    sender = sender or get_sender()
    worker_id = worker_id or f"{socket.gethostname()}-{os.getpid()}"
    poll_seconds = (
        settings.worker_poll_seconds if poll_seconds is None else poll_seconds
    )
    batch_size = settings.worker_batch_size if batch_size is None else batch_size
    lease_seconds = (
        settings.worker_lease_seconds if lease_seconds is None else lease_seconds
    )
    if poll_seconds <= 0 or batch_size <= 0 or lease_seconds <= 0:
        raise ValueError("poll/batch/lease must all be > 0")
    if lease_seconds <= settings.sender_timeout_seconds:
        raise ValueError(
            "lease must exceed the sender timeout budget so a send "
            "cannot outlive its lease"
        )
    stop = stop_event or threading.Event()
    total = 0
    cycles = 0
    _log("worker_started", worker_id=worker_id, batch_size=batch_size)
    while not stop.is_set():
        cycles += 1
        processed = 0
        db = None
        try:
            db = session_factory()
            processed = process_due_notifications(
                db,
                sender,
                worker_id=worker_id,
                limit=batch_size,
                lease_seconds=lease_seconds,
                session_factory=session_factory,
            )
        except Exception as exc:  # a bad cycle must not kill the worker
            if db is not None:
                db.rollback()
            _log("worker_cycle_error", error=f"{type(exc).__name__}: {exc}")
        finally:
            if db is not None:
                db.close()
        total += processed
        if processed:
            _log("worker_batch", processed=processed)
        if max_cycles is not None and cycles >= max_cycles:
            break
        # Full batch: more work may be waiting, poll again immediately.
        if processed < batch_size:
            stop.wait(poll_seconds)
    _log("worker_stopped", worker_id=worker_id, processed_total=total)
    return total


def main() -> None:
    parser = argparse.ArgumentParser(description="Notify Hub delivery worker")
    parser.add_argument("--once", action="store_true",
                        help="process one batch and exit")
    parser.add_argument("--poll-seconds", type=float, default=None)
    parser.add_argument("--batch-size", type=int, default=None)
    parser.add_argument("--lease-seconds", type=int, default=None)
    args = parser.parse_args()

    stop = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        _log("worker_signal", signal=signum)
        stop.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)
    run_worker(
        poll_seconds=args.poll_seconds,
        batch_size=args.batch_size,
        lease_seconds=args.lease_seconds,
        stop_event=stop,
        max_cycles=1 if args.once else None,
    )


if __name__ == "__main__":
    main()
