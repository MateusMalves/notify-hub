from __future__ import annotations

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import NotificationStatus, NotificationTemplate
from app.schemas import (
    NotificationCreate,
    NotificationOut,
    PreferenceOut,
    PreferenceUpsert,
    StatsOut,
    TemplateCreate,
    TemplateOut,
)
from app.security import require_api_key
from app.senders import Sender, get_sender
from app.services import (
    NotifyError,
    create_template,
    enqueue_notification,
    get_notification_or_404,
    get_template_or_404,
    list_notifications,
    list_preferences,
    stats,
    upsert_preference,
)

router = APIRouter()


async def notify_error_handler(_: Request, exc: NotifyError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


# ------------------------------------------------------------------ templates


@router.post(
    "/templates",
    response_model=TemplateOut,
    status_code=201,
    dependencies=[Depends(require_api_key)],
)
def create_template_endpoint(
    payload: TemplateCreate, db: Session = Depends(get_db)
):
    return create_template(
        db,
        key=payload.key,
        channel=payload.channel,
        category=payload.category,
        subject=payload.subject,
        body=payload.body,
    )


@router.get(
    "/templates",
    response_model=list[TemplateOut],
    dependencies=[Depends(require_api_key)],
)
def list_templates(db: Session = Depends(get_db)):
    return db.scalars(
        select(NotificationTemplate).order_by(NotificationTemplate.key)
    ).all()


@router.get(
    "/templates/{key}",
    response_model=TemplateOut,
    dependencies=[Depends(require_api_key)],
)
def get_template_endpoint(key: str, db: Session = Depends(get_db)):
    return get_template_or_404(db, key)


# ---------------------------------------------------------------- preferences


@router.put(
    "/preferences/{user_id}",
    response_model=PreferenceOut,
    dependencies=[Depends(require_api_key)],
)
def upsert_preference_endpoint(
    user_id: str, payload: PreferenceUpsert, db: Session = Depends(get_db)
):
    return upsert_preference(
        db,
        user_id=user_id,
        channel=payload.channel,
        category=payload.category,
        enabled=payload.enabled,
    )


@router.get(
    "/preferences/{user_id}",
    response_model=list[PreferenceOut],
    dependencies=[Depends(require_api_key)],
)
def list_preferences_endpoint(user_id: str, db: Session = Depends(get_db)):
    return list_preferences(db, user_id)


# --------------------------------------------------------------- notifications


@router.post(
    "/notifications",
    response_model=NotificationOut,
    dependencies=[Depends(require_api_key)],
)
def create_notification_endpoint(
    payload: NotificationCreate,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: Session = Depends(get_db),
    sender: Sender = Depends(get_sender),
):
    notification, replayed = enqueue_notification(
        db,
        sender,
        user_id=payload.user_id,
        template_key=payload.template_key,
        variables=payload.variables,
        idempotency_key=idempotency_key,
    )
    response.status_code = 200 if replayed else 201
    return notification


@router.get(
    "/notifications/{notification_id}",
    response_model=NotificationOut,
    dependencies=[Depends(require_api_key)],
)
def get_notification_endpoint(
    notification_id: str, db: Session = Depends(get_db)
):
    return get_notification_or_404(db, notification_id)


@router.get(
    "/notifications",
    response_model=list[NotificationOut],
    dependencies=[Depends(require_api_key)],
)
def list_notifications_endpoint(
    user_id: str | None = Query(default=None),
    status: NotificationStatus | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: Session = Depends(get_db),
):
    return list_notifications(db, user_id=user_id, status=status, limit=limit)


@router.get(
    "/stats",
    response_model=StatsOut,
    dependencies=[Depends(require_api_key)],
)
def stats_endpoint(db: Session = Depends(get_db)):
    return stats(db)
