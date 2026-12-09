"""In-app farmer notifications and per-user delivery preferences."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

CATEGORIES = (
    "recommendation_created",
    "better_market",
    "deadline_approaching",
    "monitoring_completed",
    "data_unavailable",
)
SEVERITIES = ("info", "success", "warning", "critical")
ENTITY_TYPES = ("agent_run", "monitor", "produce_batch")


def _in(column, values):
    return f"{column} IN ({', '.join(repr(value) for value in values)})"


class Notification(Base):
    __tablename__ = "notifications"
    __table_args__ = (
        CheckConstraint(_in("category", CATEGORIES), name="category"),
        CheckConstraint(_in("severity", SEVERITIES), name="severity"),
        CheckConstraint(_in("entity_type", ENTITY_TYPES), name="entity_type"),
        Index("ix_notifications_owner_created", "user_id", "created_at"),
        Index("ix_notifications_owner_unread", "user_id", "read_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"))
    category: Mapped[str] = mapped_column(String(32))
    severity: Mapped[str] = mapped_column(String(12))
    title: Mapped[str] = mapped_column(String(120))
    message: Mapped[str] = mapped_column(String(500))
    entity_type: Mapped[str] = mapped_column(String(20))
    entity_id: Mapped[UUID] = mapped_column(Uuid)
    produce_batch_id: Mapped[UUID | None] = mapped_column(Uuid, nullable=True)
    # One notification per source event: repeated events with the same key are ignored.
    dedupe_key: Mapped[str] = mapped_column(String(200), unique=True)
    delivery: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class NotificationPreference(Base):
    __tablename__ = "notification_preferences"
    __table_args__ = (
        CheckConstraint("deadline_lead_hours BETWEEN 1 AND 168", name="lead_hours_range"),
    )

    user_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    recommendation_created: Mapped[bool] = mapped_column(Boolean, default=True)
    better_market: Mapped[bool] = mapped_column(Boolean, default=True)
    deadline_approaching: Mapped[bool] = mapped_column(Boolean, default=True)
    monitoring_completed: Mapped[bool] = mapped_column(Boolean, default=True)
    data_unavailable: Mapped[bool] = mapped_column(Boolean, default=True)
    deadline_lead_hours: Mapped[int] = mapped_column(Integer, default=24)
    # Opt-in for optional external channels; ignored unless a channel is configured.
    external_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
