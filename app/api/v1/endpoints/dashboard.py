from fastapi import APIRouter, HTTPException, Response
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth import UserDependency
from app.db.session import SessionDependency
from app.schemas.dashboard import DashboardSummary
from app.services.dashboard import Dashboard

router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@router.get("/summary", response_model=DashboardSummary)
def summary(user: UserDependency, session: SessionDependency, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        return Dashboard(session).summary(user.id)
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(503) from None
