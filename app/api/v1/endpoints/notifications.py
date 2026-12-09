from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth import UserDependency
from app.db.session import SessionDependency
from app.models import Notification
from app.schemas.notifications import (
    Category,
    MarkAllResponse,
    NotificationPage,
    NotificationResponse,
    PreferencesResponse,
    PreferencesUpdate,
    UnreadCount,
)
from app.schemas.produce import utc
from app.services.notification import NotificationCenter, notify_deadlines, preferences

router = APIRouter(prefix="/notifications", tags=["notifications"])
NO_STORE = "private, no-store"


def link(row: Notification) -> str:
    # Links are derived server-side from the typed entity, never stored free text.
    if row.entity_type == "agent_run":
        return f"/recommendations/{row.entity_id}"
    if row.entity_type == "produce_batch":
        return f"/produce/{row.entity_id}"
    return "/monitoring"


def view(row: Notification) -> NotificationResponse:
    return NotificationResponse(
        id=row.id,
        category=row.category,
        severity=row.severity,
        title=row.title,
        message=row.message,
        entity_type=row.entity_type,
        entity_id=row.entity_id,
        produce_batch_id=row.produce_batch_id,
        link=link(row),
        created_at=utc(row.created_at),
        read_at=utc(row.read_at) if row.read_at else None,
        read=row.read_at is not None,
    )


def storage(session, action):
    try:
        return action()
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(503) from None


@router.get("", response_model=NotificationPage)
def notifications(
    user: UserDependency,
    session: SessionDependency,
    request: Request,
    response: Response,
    unread_only: bool = False,
    category: Category | None = None,
    page: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
):
    response.headers["Cache-Control"] = NO_STORE
    settings = request.app.state.settings

    def load():
        # Deadline reminders are also produced by the worker; this keeps them current on read.
        notify_deadlines(session, settings, user_id=user.id)
        center = NotificationCenter(session, settings)
        rows, total = center.page(
            user.id, unread_only=unread_only, category=category, page=page, page_size=page_size
        )
        return NotificationPage(
            items=[view(row) for row in rows],
            total=total,
            unread_count=center.unread_count(user.id),
            page=page,
            page_size=page_size,
        )

    return storage(session, load)


@router.get("/unread-count", response_model=UnreadCount)
def unread_count(user: UserDependency, session: SessionDependency, response: Response):
    response.headers["Cache-Control"] = NO_STORE
    return storage(
        session, lambda: UnreadCount(unread_count=NotificationCenter(session).unread_count(user.id))
    )


@router.post("/read-all", response_model=MarkAllResponse)
def read_all(user: UserDependency, session: SessionDependency, response: Response):
    response.headers["Cache-Control"] = NO_STORE

    def action():
        center = NotificationCenter(session)
        updated = center.mark_all_read(user.id)
        return MarkAllResponse(updated=updated, unread_count=center.unread_count(user.id))

    return storage(session, action)


@router.post("/{id}/read", response_model=NotificationResponse)
def read(id: UUID, user: UserDependency, session: SessionDependency, response: Response):
    response.headers["Cache-Control"] = NO_STORE
    row = storage(session, lambda: NotificationCenter(session).mark_read(user.id, id))
    if row is None:
        raise HTTPException(404)
    return view(row)


def preferences_view(row, settings) -> PreferencesResponse:
    return PreferencesResponse(
        recommendation_created=row.recommendation_created,
        better_market=row.better_market,
        deadline_approaching=row.deadline_approaching,
        monitoring_completed=row.monitoring_completed,
        data_unavailable=row.data_unavailable,
        deadline_lead_hours=row.deadline_lead_hours,
        external_enabled=row.external_enabled,
        available_external_channels=list(settings.notification_channels),
        updated_at=utc(row.updated_at) if row.updated_at else None,
    )


@router.get("/preferences", response_model=PreferencesResponse)
def get_preferences(
    user: UserDependency, session: SessionDependency, request: Request, response: Response
):
    response.headers["Cache-Control"] = NO_STORE
    settings = request.app.state.settings
    return storage(
        session, lambda: preferences_view(preferences(session, user.id, settings), settings)
    )


@router.put("/preferences", response_model=PreferencesResponse)
def put_preferences(
    data: PreferencesUpdate,
    user: UserDependency,
    session: SessionDependency,
    request: Request,
    response: Response,
):
    response.headers["Cache-Control"] = NO_STORE
    settings = request.app.state.settings

    def save():
        row = preferences(session, user.id, settings)
        for key, value in data.model_dump().items():
            setattr(row, key, value)
        row.updated_at = datetime.now(UTC)
        session.add(row)
        session.commit()
        return preferences_view(row, settings)

    return storage(session, save)
