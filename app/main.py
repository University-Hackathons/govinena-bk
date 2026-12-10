import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.v1.endpoints.health import router as health_router
from app.api.v1.router import router as v1_router
from app.core.config import Settings, get_settings
from app.core.errors import register_exception_handlers
from app.core.logging import RequestLoggingMiddleware, configure_logging
from app.core.security import RateLimitMiddleware, SecurityHeadersMiddleware
from app.db.session import build_engine, build_session_factory
from app.providers.routes import RouteCache
from app.schemas.errors import ErrorResponse
from app.services.monitoring_worker import MonitoringWorker


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        configure_logging(settings.log_level)
        stop, task = asyncio.Event(), None
        # Tests drive the worker explicitly; elsewhere the durable loop runs in-process.
        if settings.monitoring_worker_enabled and settings.environment != "test":
            task = asyncio.create_task(MonitoringWorker(app).run_forever(stop))
        try:
            yield
        finally:
            stop.set()
            if task:
                try:
                    await asyncio.wait_for(task, timeout=10)
                except (TimeoutError, asyncio.CancelledError):
                    task.cancel()
            app.state.engine.dispose()

    application = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        description="GoviNena farmer market decision support backend.",
        lifespan=lifespan,
        docs_url="/docs" if settings.api_docs else None,
        redoc_url="/redoc" if settings.api_docs else None,
        openapi_url="/openapi.json" if settings.api_docs else None,
        responses={
            401: {"model": ErrorResponse},
            403: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            500: {"model": ErrorResponse},
        },
    )
    application.state.settings = settings
    application.state.route_cache = RouteCache()
    application.state.engine = build_engine(settings)
    application.state.session_factory = build_session_factory(application.state.engine)
    register_exception_handlers(application)
    application.include_router(health_router)
    application.include_router(v1_router, prefix="/api/v1")
    # Starlette runs the last-added middleware outermost: CORS → logging → headers → limits.
    application.add_middleware(RateLimitMiddleware, settings=settings)
    application.add_middleware(SecurityHeadersMiddleware, settings=settings)
    application.add_middleware(RequestLoggingMiddleware)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[str(origin).rstrip("/") for origin in settings.cors_origins],
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Request-ID"],
        expose_headers=["X-Request-ID", "Retry-After"],
    )
    return application


app = create_app()
