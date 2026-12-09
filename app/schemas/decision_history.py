from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from app.schemas.catalog import CatalogID

Decision = Literal["pending", "accepted", "rejected", "modified"]
OutcomeStatus = Literal["not_recorded", "incomplete", "complete"]
SafeText = Annotated[str, StringConstraints(max_length=120, pattern=r"^[^\x00-\x1f\x7f]*$")]


class OutcomeInput(BaseModel):
    """Every field is optional: farmers may report a partial outcome and complete it later."""

    model_config = ConfigDict(extra="forbid")
    expected_version: int | None = Field(default=None, ge=0)
    sold_at: AwareDatetime | None = None
    market_id: CatalogID | None = None
    market_name_other: SafeText | None = None
    quantity_sold_kg: Annotated[Decimal, Field(gt=0, le=1_000_000, decimal_places=3)] | None = None
    price_per_kg: Annotated[Decimal, Field(ge=0, le=1_000_000, decimal_places=2)] | None = None
    transport_cost_lkr: Annotated[Decimal, Field(ge=0, le=100_000_000, decimal_places=2)] | None = (
        None
    )
    other_costs_lkr: Annotated[Decimal, Field(ge=0, le=100_000_000, decimal_places=2)] | None = None
    notes: Annotated[str, StringConstraints(max_length=1000)] | None = None

    @model_validator(mode="after")
    def one_market(self):
        if self.market_id and self.market_name_other and self.market_name_other.strip():
            raise ValueError("Choose a catalog market or enter another market, not both")
        return self


class ModifiedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["modified"]
    note: Annotated[str, StringConstraints(min_length=3, max_length=500, strip_whitespace=True)]


class OutcomeResponse(BaseModel):
    """Farmer-reported actual values. `kind` marks them as reported, never as estimates."""

    kind: Literal["reported_actual"] = "reported_actual"
    status: OutcomeStatus
    missing_fields: list[str]
    version: int | None
    sold_at: datetime | None
    market_id: str | None
    market_name: str | None
    quantity_sold_kg: Decimal | None
    price_per_kg: Decimal | None
    transport_cost_lkr: Decimal | None
    other_costs_lkr: Decimal | None
    notes: str | None
    actual_gross_lkr: Decimal | None
    actual_total_cost_lkr: Decimal | None
    actual_net_lkr: Decimal | None
    difference_lkr: Decimal | None
    difference_pct: Decimal | None
    followed_recommendation: bool | None
    updated_at: datetime | None


class EstimateResponse(BaseModel):
    kind: Literal["estimate"] = "estimate"
    market_id: str
    market_name: str
    expected_net_proceeds_lkr: Decimal
    expected_gross_revenue_lkr: Decimal | None
    total_cost_lkr: Decimal | None
    price_per_kg: Decimal | None
    assessed_at: datetime


class RecordSummary(BaseModel):
    id: UUID
    produce_batch_id: UUID
    source_type: Literal["agent_run", "monitor_revision"]
    agent_run_id: UUID | None
    revision_id: UUID | None
    monitor_id: UUID | None
    crop_id: str
    crop_name: str
    quantity_kg: Decimal
    decision: Decision
    decision_note: str | None
    decided_at: datetime | None
    superseded_by_id: UUID | None
    previous_record_id: UUID | None
    estimate: EstimateResponse
    outcome: OutcomeResponse
    snapshot_verified: bool
    captured_at: datetime


class HistoryEvent(BaseModel):
    id: UUID
    kind: str
    actor: str
    details: dict
    created_at: datetime


class RecordDetail(RecordSummary):
    snapshot: dict
    events: list[HistoryEvent]
    disclosure: str


class HistoryPage(BaseModel):
    items: list[RecordSummary]
    total: int
    page: int
    page_size: int
    disclosure: str
