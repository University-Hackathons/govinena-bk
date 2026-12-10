import logging
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Request, Response
from sqlalchemy import text

from app.schemas.health import HealthResponse, ReadinessChecks, ReadinessResponse

router = APIRouter(tags=["health"])
logger = logging.getLogger(__name__)
ROOT = Path(__file__).resolve().parents[4]


@lru_cache
def migration_head() -> str | None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config).get_current_head()


@router.get("/health", response_model=HealthResponse)
async def health() -> HealthResponse:
    """Report process liveness; no external services are checked."""
    return HealthResponse()


@router.get(
    "/ready", response_model=ReadinessResponse, responses={503: {"model": ReadinessResponse}}
)
def ready(request: Request, response: Response) -> ReadinessResponse:
    """Readiness for traffic: database reachable, schema at the latest migration, auth set.

    Failure reasons are reported as fixed codes only; no connection strings or error text.
    """
    app, settings = request.app, request.app.state.settings
    now = datetime.now(UTC)
    database, migrations = "unavailable", "unknown"
    try:
        with app.state.engine.connect() as connection:
            connection.execute(text("SELECT 1"))
            database = "ok"
            try:
                current = connection.execute(
                    text("SELECT version_num FROM alembic_version")
                ).scalar()
            except Exception:
                current = None
            migrations = "ok" if current and current == migration_head() else "pending"
    except Exception as exc:
        logger.warning("Readiness database check failed", extra={"error_type": type(exc).__name__})
    authentication = (
        "configured" if settings.supabase_url and settings.supabase_publishable_key else "missing"
    )
    heartbeat = getattr(app.state, "worker_heartbeat", None)
    if not settings.monitoring_worker_enabled or settings.environment == "test":
        worker = "disabled"
    elif heartbeat is None:
        worker = "starting"
    elif now - heartbeat > timedelta(seconds=max(3 * settings.monitoring_poll_seconds, 120)):
        worker = "stalled"
    else:
        worker = "ok"
    is_ready = database == "ok" and migrations == "ok" and authentication == "configured"
    response.status_code = 200 if is_ready else 503
    response.headers["Cache-Control"] = "no-store"
    return ReadinessResponse(
        status="ready" if is_ready else "not_ready",
        environment=settings.environment,
        version=app.version,
        checked_at=now,
        worker_heartbeat_at=heartbeat,
        checks=ReadinessChecks(
            database=database,
            migrations=migrations,
            authentication=authentication,
            monitoring_worker=worker,
        ),
    )
