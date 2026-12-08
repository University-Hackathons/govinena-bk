from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth import UserDependency
from app.db.session import SessionDependency
from app.schemas.monitoring import (
    CheckResponse,
    MonitorActionRequest,
    MonitorDetailResponse,
    MonitorResponse,
    MonitorStatus,
    RevisionDecisionRequest,
    StartMonitoringRequest,
)
from app.services.monitoring import (
    MonitoringService,
    monitor_detail,
    monitor_response,
    owned_monitor,
)
from app.services.monitoring_worker import run_worker

router = APIRouter(prefix="/monitoring", tags=["monitoring"])
NO_STORE = "private, no-store"


def guarded(session, action):
    try:
        return action()
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(503) from None


@router.post("", response_model=MonitorDetailResponse, status_code=201)
def start(
    data: StartMonitoringRequest,
    user: UserDependency,
    session: SessionDependency,
    request: Request,
    response: Response,
):
    response.headers["Cache-Control"] = NO_STORE
    service = MonitoringService(session, request.app.state.settings)
    return guarded(session, lambda: monitor_detail(session, service.start(user.id, data)))


@router.get("", response_model=list[MonitorResponse])
def monitors(
    user: UserDependency,
    session: SessionDependency,
    request: Request,
    response: Response,
    status: MonitorStatus | None = None,
):
    response.headers["Cache-Control"] = NO_STORE
    service = MonitoringService(session, request.app.state.settings)
    return guarded(
        session,
        lambda: [monitor_response(session, row) for row in service.list(user.id, status)],
    )


@router.get("/{id}", response_model=MonitorDetailResponse)
def monitor(id: UUID, user: UserDependency, session: SessionDependency, response: Response):
    response.headers["Cache-Control"] = NO_STORE
    return guarded(session, lambda: monitor_detail(session, owned_monitor(session, user.id, id)))


def transition(name):
    def endpoint(
        id: UUID,
        data: MonitorActionRequest,
        user: UserDependency,
        session: SessionDependency,
        request: Request,
        response: Response,
    ):
        response.headers["Cache-Control"] = NO_STORE
        service = MonitoringService(session, request.app.state.settings)
        method = getattr(service, name)
        return guarded(session, lambda: monitor_detail(session, method(user.id, id, data.version)))

    endpoint.__name__ = f"{name}_monitoring"
    return endpoint


for _name in ("pause", "resume", "stop"):
    router.add_api_route(
        f"/{{id}}/{_name}",
        transition(_name),
        methods=["POST"],
        response_model=MonitorDetailResponse,
    )


@router.post("/{id}/check", response_model=CheckResponse, status_code=202)
def check(
    id: UUID,
    user: UserDependency,
    session: SessionDependency,
    request: Request,
    background: BackgroundTasks,
    response: Response,
):
    response.headers["Cache-Control"] = NO_STORE
    service = MonitoringService(session, request.app.state.settings)
    job_id, queued = guarded(session, lambda: service.request_check(user.id, id))
    background.add_task(run_worker, request.app)
    return CheckResponse(monitor_id=id, job_id=job_id, queued=queued)


@router.post("/{id}/revisions/{revision_id}/decision", response_model=MonitorDetailResponse)
def decide(
    id: UUID,
    revision_id: UUID,
    data: RevisionDecisionRequest,
    user: UserDependency,
    session: SessionDependency,
    request: Request,
    response: Response,
):
    response.headers["Cache-Control"] = NO_STORE
    service = MonitoringService(session, request.app.state.settings)
    return guarded(
        session,
        lambda: monitor_detail(session, service.decide(user.id, id, revision_id, data.action)),
    )
