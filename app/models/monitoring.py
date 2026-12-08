"""Continuous recommendation monitoring: monitors, durable jobs, events and revisions."""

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
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

MONITOR_STATUSES = ("active", "paused", "completed", "expired", "cancelled")
LIVE_STATUSES = ("active", "paused")
JOB_STATUSES = ("pending", "running", "succeeded", "failed", "skipped")
REVISION_STATUSES = ("proposed", "accepted", "rejected", "superseded")


class MonitoredRecommendation(Base):
    __tablename__ = "monitored_recommendations"
    __table_args__ = (
        CheckConstraint(
            "status IN ('active', 'paused', 'completed', 'expired', 'cancelled')",
            name="status",
        ),
        CheckConstraint("check_interval_minutes BETWEEN 5 AND 1440", name="interval_range"),
        CheckConstraint("min_improvement_lkr >= 0", name="nonnegative_lkr_threshold"),
        CheckConstraint(
            "min_improvement_pct >= 0 AND min_improvement_pct <= 100", name="pct_threshold"
        ),
        Index("ix_monitored_recommendations_owner_created", "farmer_id", "created_at"),
        Index("ix_monitored_recommendations_due", "status", "next_check_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    farmer_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("farmer_profiles.user_id", ondelete="RESTRICT")
    )
    produce_batch_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("produce_batches.id", ondelete="RESTRICT"), index=True
    )
    original_run_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("agent_runs.id", ondelete="RESTRICT")
    )
    # Equals produce_batch_id while active/paused, otherwise NULL: one live monitor per batch.
    live_batch_id: Mapped[UUID | None] = mapped_column(Uuid, unique=True, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")
    version: Mapped[int] = mapped_column(Integer, default=0)
    constraints: Mapped[dict] = mapped_column(JSON)
    candidate_market_ids: Mapped[list] = mapped_column(JSON)
    monitor_until: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    check_interval_minutes: Mapped[int] = mapped_column(Integer)
    min_improvement_lkr: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    min_improvement_pct: Mapped[Decimal] = mapped_column(Numeric(6, 3))
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    source_versions: Mapped[dict] = mapped_column(JSON)
    source_fingerprint: Mapped[str] = mapped_column(String(64))
    current_recommendation: Mapped[dict] = mapped_column(JSON)
    data_status: Mapped[str] = mapped_column(String(16), default="ok")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MonitoringJob(Base):
    __tablename__ = "monitoring_jobs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'running', 'succeeded', 'failed', 'skipped')", name="status"
        ),
        CheckConstraint("reason IN ('price_change', 'periodic', 'manual')", name="reason"),
        Index("ix_monitoring_jobs_claim", "status", "available_at"),
        Index("ix_monitoring_jobs_monitor", "monitor_id", "status"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    monitor_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("monitored_recommendations.id", ondelete="CASCADE")
    )
    reason: Mapped[str] = mapped_column(String(16))
    # Unique per trigger: the same price change or periodic slot can only be queued once.
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3)
    available_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_token: Mapped[UUID | None] = mapped_column(Uuid)
    trigger: Mapped[dict] = mapped_column(JSON, default=dict)
    outcome: Mapped[str | None] = mapped_column(String(40))
    last_error: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class MonitoringEvent(Base):
    __tablename__ = "monitoring_events"
    __table_args__ = (Index("ix_monitoring_events_monitor_created", "monitor_id", "created_at"),)

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    monitor_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("monitored_recommendations.id", ondelete="CASCADE")
    )
    job_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("monitoring_jobs.id", ondelete="SET NULL"), nullable=True
    )
    kind: Mapped[str] = mapped_column(String(40))
    message: Mapped[str] = mapped_column(String(500))
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RecommendationRevision(Base):
    __tablename__ = "recommendation_revisions"
    __table_args__ = (
        CheckConstraint(
            "status IN ('proposed', 'accepted', 'rejected', 'superseded')", name="status"
        ),
        Index("ix_recommendation_revisions_fingerprint", "monitor_id", "fingerprint", unique=True),
        Index("ix_recommendation_revisions_number", "monitor_id", "number", unique=True),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    monitor_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("monitored_recommendations.id", ondelete="CASCADE")
    )
    job_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("monitoring_jobs.id", ondelete="SET NULL"), nullable=True
    )
    agent_run_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    number: Mapped[int] = mapped_column(Integer)
    fingerprint: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="proposed")
    trigger_reason: Mapped[str] = mapped_column(String(16))
    previous: Mapped[dict] = mapped_column(JSON)
    proposed: Mapped[dict] = mapped_column(JSON)
    baseline_net_lkr: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    improvement_lkr: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    improvement_pct: Mapped[Decimal | None] = mapped_column(Numeric(9, 3))
    explanation: Mapped[str] = mapped_column(String(1000))
    reasoning_source: Mapped[str] = mapped_column(String(16))
    comparison: Mapped[dict] = mapped_column(JSON)
    source_versions: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
