from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

MonitorStatus = Literal["active", "paused", "completed", "expired", "cancelled"]
RevisionStatus = Literal["proposed", "accepted", "rejected", "superseded"]
TriggerReason = Literal["price_change", "periodic", "manual"]


class StartMonitoringRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_run_id: UUID
    monitor_until: AwareDatetime | None = None
    check_interval_minutes: Annotated[int, Field(ge=5, le=1440)] | None = None
    min_improvement_lkr: Annotated[Decimal, Field(ge=0, le=10_000_000, decimal_places=2)] | None = (
        None
    )
    min_improvement_pct: Annotated[Decimal, Field(ge=0, le=100, decimal_places=3)] | None = None


class MonitorActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int = Field(ge=0)


class RevisionDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["accept", "reject"]


class RecommendationSnapshot(BaseModel):
    market_id: str
    market_name: str
    expected_net_proceeds_lkr: Decimal
    observation_id: UUID | None = None
    price_per_kg: Decimal | None = None
    observed_at: datetime | None = None
    arrival_at: datetime | None = None
    assessed_at: datetime | None = None
    source: Literal["original_run", "revision"]
    revision_id: UUID | None = None


class MonitoringEventResponse(BaseModel):
    id: UUID
    kind: str
    message: str
    details: dict
    created_at: datetime


class RevisionResponse(BaseModel):
    id: UUID
    number: int
    status: RevisionStatus
    trigger_reason: TriggerReason
    previous: RecommendationSnapshot
    proposed: RecommendationSnapshot
    baseline_net_lkr: Decimal
    improvement_lkr: Decimal
    improvement_pct: Decimal | None
    explanation: str
    reasoning_source: Literal["agent", "deterministic"]
    agent_run_id: UUID | None
    created_at: datetime
    decided_at: datetime | None


class MonitorResponse(BaseModel):
    id: UUID
    produce_batch_id: UUID
    original_run_id: UUID
    crop_id: str
    quantity_kg: Decimal
    status: MonitorStatus
    version: int
    data_status: Literal["ok", "unavailable"]
    candidate_market_ids: list[str]
    monitor_until: datetime
    check_interval_minutes: int
    min_improvement_lkr: Decimal
    min_improvement_pct: Decimal
    last_checked_at: datetime | None
    next_check_at: datetime | None
    current_recommendation: RecommendationSnapshot
    pending_revision: RevisionResponse | None = None
    consecutive_failures: int
    created_at: datetime
    updated_at: datetime
    ended_at: datetime | None


class MonitorDetailResponse(MonitorResponse):
    events: list[MonitoringEventResponse]
    revisions: list[RevisionResponse]


class CheckResponse(BaseModel):
    monitor_id: UUID
    job_id: UUID | None
    queued: bool
