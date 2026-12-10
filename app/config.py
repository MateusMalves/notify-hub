from __future__ import annotations

import os


class Settings:
    def __init__(self) -> None:
        self.database_url: str = os.getenv(
            "DATABASE_URL", "sqlite:///./notify_hub.db"
        )
        # Demo-grade shared key. Set NOTIFY_API_KEY in real deployments;
        # this is a single-tenant demo, not multi-tenant IAM.
        self.api_key: str = os.getenv("NOTIFY_API_KEY", "demo-notify-key")
        self.max_attempts: int = int(os.getenv("NOTIFY_MAX_ATTEMPTS", "3"))
        # Comma-separated user ids the simulated sender always fails for.
        # Lets a local curl demo exercise retry -> failed honestly.
        raw_fail = os.getenv("NOTIFY_FAIL_USER_IDS", "")
        self.fail_user_ids: frozenset[str] = frozenset(
            part.strip() for part in raw_fail.split(",") if part.strip()
        )
        # Autonomous worker (python -m app.worker) tuning.
        self.worker_poll_seconds: float = float(
            os.getenv("NOTIFY_WORKER_POLL_SECONDS", "1")
        )
        self.worker_batch_size: int = int(
            os.getenv("NOTIFY_WORKER_BATCH_SIZE", "20")
        )
        self.worker_lease_seconds: int = int(
            os.getenv("NOTIFY_WORKER_LEASE_SECONDS", "30")
        )
        # A sender MUST give up within this budget. The lease has to
        # outlive it (plus heartbeat renewal during the send), otherwise
        # a slow-but-alive worker loses ownership mid-flight and a second
        # worker can deliver the same notification externally.
        self.sender_timeout_seconds: float = float(
            os.getenv("NOTIFY_SENDER_TIMEOUT_SECONDS", "10")
        )
        if self.worker_poll_seconds <= 0:
            raise ValueError("NOTIFY_WORKER_POLL_SECONDS must be > 0")
        if self.worker_batch_size <= 0:
            raise ValueError("NOTIFY_WORKER_BATCH_SIZE must be > 0")
        if self.worker_lease_seconds <= 0:
            raise ValueError("NOTIFY_WORKER_LEASE_SECONDS must be > 0")
        if self.sender_timeout_seconds <= 0:
            raise ValueError("NOTIFY_SENDER_TIMEOUT_SECONDS must be > 0")
        if self.worker_lease_seconds <= self.sender_timeout_seconds:
            raise ValueError(
                "NOTIFY_WORKER_LEASE_SECONDS must exceed "
                "NOTIFY_SENDER_TIMEOUT_SECONDS so a send cannot outlive "
                "its lease"
            )


settings = Settings()
