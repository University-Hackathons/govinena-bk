from datetime import datetime
from typing import Literal

from pydantic import BaseModel


class HealthResponse(BaseModel):
    status: Literal["ok"] = "ok"


class ReadinessChecks(BaseModel):
    database: Literal["ok", "unavailable"]
    migrations: Literal["ok", "pending", "unknown"]
    authentication: Literal["configured", "missing"]
    # Informational: a stalled worker degrades monitoring but must not take the API out of
    # the load balancer.
    monitoring_worker: Literal["ok", "starting", "stalled", "disabled"]


class ReadinessResponse(BaseModel):
    status: Literal["ready", "not_ready"]
    environment: str
    version: str
    checked_at: datetime
    worker_heartbeat_at: datetime | None
    checks: ReadinessChecks
