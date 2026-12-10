from __future__ import annotations

from fastapi import FastAPI

from app.api import notify_error_handler, router
from app.services import NotifyError


def create_app() -> FastAPI:
    app = FastAPI(
        title="Notify Hub",
        description=(
            "Multi-channel notification service: templates with variables, "
            "per-user channel preferences, idempotent enqueue, opt-out "
            "suppression for marketing, and an autonomous worker that "
            "claims queued notifications and retries with backoff."
        ),
        version="0.1.0",
    )
    app.add_exception_handler(NotifyError, notify_error_handler)
    app.include_router(router)
    return app


app = create_app()
