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


settings = Settings()
