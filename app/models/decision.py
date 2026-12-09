"""Decision history: immutable recommendation snapshots, farmer decisions and reported outcomes."""

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    Uuid,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

DECISIONS = ("pending", "accepted", "rejected", "modified")
SOURCES = ("agent_run", "monitor_revision")

# Columns that describe what was recommended. They are written once and never updated.
IMMUTABLE = (
    "farmer_id",
    "produce_batch_id",
    "source_type",
    "agent_run_id",
    "revision_id",
    "monitor_id",
    "previous_record_id",
    "crop_id",
    "crop_name",
    "quantity_kg",
    "recommended_market_id",
    "recommended_market_name",
    "estimated_net_lkr",
    "recommended_at",
    "snapshot",
    "snapshot_sha256",
    "captured_at",
)


class ImmutableSnapshotError(RuntimeError):
    pass


class DecisionRecord(Base):
    __tablename__ = "decision_records"
    __table_args__ = (
        CheckConstraint(
            "decision IN ('pending', 'accepted', 'rejected', 'modified')", name="decision"
        ),
        CheckConstraint("source_type IN ('agent_run', 'monitor_revision')", name="source_type"),
        CheckConstraint(
            "(source_type = 'agent_run' AND agent_run_id IS NOT NULL) OR "
            "(source_type = 'monitor_revision' AND revision_id IS NOT NULL)",
            name="source_reference",
        ),
        Index("ix_decision_records_owner_recommended", "farmer_id", "recommended_at"),
        Index("ix_decision_records_owner_crop", "farmer_id", "crop_id"),
        Index("ix_decision_records_owner_market", "farmer_id", "recommended_market_id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    farmer_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("farmer_profiles.user_id", ondelete="RESTRICT")
    )
    produce_batch_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("produce_batches.id", ondelete="RESTRICT"), index=True
    )
    source_type: Mapped[str] = mapped_column(String(20))
    agent_run_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("agent_runs.id", ondelete="RESTRICT"), unique=True, nullable=True
    )
    revision_id: Mapped[UUID | None] = mapped_column(
        Uuid,
        ForeignKey("recommendation_revisions.id", ondelete="RESTRICT"),
        unique=True,
        nullable=True,
    )
    monitor_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("monitored_recommendations.id", ondelete="RESTRICT"), nullable=True
    )
    previous_record_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("decision_records.id", ondelete="RESTRICT"), nullable=True
    )
    crop_id: Mapped[str] = mapped_column(String(64))
    crop_name: Mapped[str] = mapped_column(String(120))
    quantity_kg: Mapped[Decimal] = mapped_column(Numeric(10, 3))
    recommended_market_id: Mapped[str] = mapped_column(String(64))
    recommended_market_name: Mapped[str] = mapped_column(String(160))
    estimated_net_lkr: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    recommended_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    snapshot: Mapped[dict] = mapped_column(JSON)
    snapshot_sha256: Mapped[str] = mapped_column(String(64))
    captured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # Mutable decision state; every change is mirrored in decision_events.
    decision: Mapped[str] = mapped_column(String(12), default="pending")
    decision_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    superseded_by_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


@event.listens_for(DecisionRecord, "before_update")
def _guard_snapshot(mapper, connection, target):
    state = inspect(target)
    changed = [name for name in IMMUTABLE if state.attrs[name].history.has_changes()]
    if changed:
        raise ImmutableSnapshotError(f"Recommendation snapshot fields are immutable: {changed}")


class DecisionEvent(Base):
    __tablename__ = "decision_events"
    __table_args__ = (Index("ix_decision_events_record_created", "record_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    record_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("decision_records.id", ondelete="CASCADE")
    )
    kind: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str] = mapped_column(String(16))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SaleOutcome(Base):
    """Farmer-reported actual outcome. Never mixed with estimates."""

    __tablename__ = "sale_outcomes"
    __table_args__ = (
        CheckConstraint("quantity_sold_kg IS NULL OR quantity_sold_kg > 0", name="quantity"),
        CheckConstraint("price_per_kg IS NULL OR price_per_kg >= 0", name="price"),
        CheckConstraint("transport_cost_lkr IS NULL OR transport_cost_lkr >= 0", name="transport"),
        CheckConstraint("other_costs_lkr IS NULL OR other_costs_lkr >= 0", name="other_costs"),
        CheckConstraint(
            "market_id IS NULL OR market_name_other IS NULL", name="single_market_source"
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    record_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("decision_records.id", ondelete="CASCADE"), unique=True
    )
    farmer_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("farmer_profiles.user_id", ondelete="RESTRICT")
    )
    # One reported sale per batch, whichever recommendation record it is attached to.
    produce_batch_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("produce_batches.id", ondelete="RESTRICT"), unique=True
    )
    sold_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    market_id: Mapped[str | None] = mapped_column(
        String(64), ForeignKey("markets.id", ondelete="RESTRICT")
    )
    market_name_other: Mapped[str | None] = mapped_column(String(120))
    quantity_sold_kg: Mapped[Decimal | None] = mapped_column(Numeric(10, 3))
    price_per_kg: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    transport_cost_lkr: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    other_costs_lkr: Mapped[Decimal | None] = mapped_column(Numeric(16, 2))
    notes: Mapped[str | None] = mapped_column(Text)
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
