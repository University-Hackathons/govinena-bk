"""Farmer notifications.

`NotificationCenter` is the single internal delivery service: it applies preferences,
de-duplicates by source-event key, persists the in-app notification, then hands it to
optional external channels. External failures never affect in-app delivery.
The synthetic `/agent/demo` keeps its explicit no-op notifier.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.models import Notification, NotificationPreference, ProduceBatch
from app.schemas.agent import Recommendation
from app.schemas.produce import utc

logger = logging.getLogger(__name__)

SEVERITY = {
    "recommendation_created": "info",
    "better_market": "success",
    "deadline_approaching": "warning",
    "monitoring_completed": "info",
    "data_unavailable": "warning",
}


class NotificationService(Protocol):
    def notify(self, recommendation: Recommendation) -> bool: ...


class NoOpNotificationService:
    def notify(self, recommendation: Recommendation) -> bool:
        """Placeholder for the synthetic demo. No email, SMS, or external side effect."""
        return False


class DeliveryChannel(Protocol):
    name: str

    def deliver(self, notification: Notification) -> None: ...


class LogChannel:
    """Example optional channel. Logs identifiers only, never message content."""

    name = "log"

    def deliver(self, notification: Notification) -> None:
        logger.info(
            "Notification delivered",
            extra={"notification_id": str(notification.id), "category": notification.category},
        )


CHANNELS = {"log": LogChannel}


def preferences(session, user_id, settings=None) -> NotificationPreference:
    row = session.get(NotificationPreference, user_id)
    if row is None:
        row = NotificationPreference(
            user_id=user_id,
            recommendation_created=True,
            better_market=True,
            deadline_approaching=True,
            monitoring_completed=True,
            data_unavailable=True,
            deadline_lead_hours=settings.notification_default_deadline_hours if settings else 24,
            external_enabled=False,
            updated_at=datetime.now(UTC),
        )
    return row


class NotificationCenter:
    def __init__(self, session, settings=None, channels: list[DeliveryChannel] | None = None):
        self.session, self.settings = session, settings
        names = settings.notification_channels if settings is not None else []
        self.channels = channels if channels is not None else [CHANNELS[name]() for name in names]

    def publish(
        self,
        *,
        user_id: UUID,
        category: str,
        dedupe_key: str,
        title: str,
        message: str,
        entity_type: str,
        entity_id: UUID,
        produce_batch_id: UUID | None = None,
        now: datetime | None = None,
    ) -> Notification | None:
        """Create one notification per source event. The caller owns the commit."""
        prefs = preferences(self.session, user_id, self.settings)
        if not getattr(prefs, category):
            return None
        if self.session.scalar(
            select(Notification.id).where(Notification.dedupe_key == dedupe_key)
        ):
            return None
        row = Notification(
            id=uuid4(),
            user_id=user_id,
            category=category,
            severity=SEVERITY[category],
            title=title[:120],
            message=message[:500],
            entity_type=entity_type,
            entity_id=entity_id,
            produce_batch_id=produce_batch_id,
            dedupe_key=dedupe_key[:200],
            delivery={"in_app": "delivered"},
            created_at=now or datetime.now(UTC),
            read_at=None,
        )
        try:
            with self.session.begin_nested():
                self.session.add(row)
        except IntegrityError:
            return None  # A concurrent publisher already stored this event.
        if prefs.external_enabled and self.channels:
            outcomes = {}
            for channel in self.channels:
                try:
                    channel.deliver(row)
                    outcomes[channel.name] = "delivered"
                except Exception as exc:
                    logger.warning(
                        "External notification channel failed",
                        extra={"channel": channel.name, "error_type": type(exc).__name__},
                    )
                    outcomes[channel.name] = "failed"
            row.delivery = {**row.delivery, **outcomes}
        return row

    # ------------------------------------------------------------------ queries

    def page(self, user_id, *, unread_only=False, category=None, page=1, page_size=20):
        query = select(Notification).where(Notification.user_id == user_id)
        if unread_only:
            query = query.where(Notification.read_at.is_(None))
        if category:
            query = query.where(Notification.category == category)
        total = self.session.scalar(select(func.count()).select_from(query.subquery()))
        rows = self.session.scalars(
            query.order_by(Notification.created_at.desc(), Notification.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return rows, total

    def unread_count(self, user_id) -> int:
        return self.session.scalar(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user_id, Notification.read_at.is_(None))
        )

    def mark_read(self, user_id, id) -> Notification | None:
        row = self.session.scalar(
            select(Notification).where(Notification.id == id, Notification.user_id == user_id)
        )
        if row is not None and row.read_at is None:
            row.read_at = datetime.now(UTC)
            self.session.commit()
        return row

    def mark_all_read(self, user_id) -> int:
        updated = self.session.execute(
            update(Notification)
            .where(Notification.user_id == user_id, Notification.read_at.is_(None))
            .values(read_at=datetime.now(UTC))
        ).rowcount
        self.session.commit()
        return updated


def safe_publish(session, settings=None, **fields) -> Notification | None:
    """Publish from an event flow without ever breaking that flow."""
    try:
        return NotificationCenter(session, settings).publish(**fields)
    except Exception as exc:
        logger.warning("Notification publish failed", extra={"error_type": type(exc).__name__})
        return None


# ---------------------------------------------------------------------- deadline reminders


def notify_deadlines(session, settings, user_id=None, now=None) -> int:
    """Remind once per batch deadline when an available batch enters the lead window."""
    now = now or datetime.now(UTC)
    max_hours = 168
    query = select(ProduceBatch).where(
        ProduceBatch.status == "available",
        ProduceBatch.sell_by > now,
        ProduceBatch.sell_by <= now + timedelta(hours=max_hours),
    )
    if user_id is not None:
        query = query.where(ProduceBatch.farmer_id == user_id)
    center, created = NotificationCenter(session, settings), 0
    for batch in session.scalars(query).all():
        sell_by = utc(batch.sell_by)
        lead = preferences(session, batch.farmer_id, settings).deadline_lead_hours
        if sell_by > now + timedelta(hours=lead):
            continue
        hours = max(1, round((sell_by - now).total_seconds() / 3600))
        if center.publish(
            user_id=batch.farmer_id,
            category="deadline_approaching",
            dedupe_key=f"deadline:{batch.id}:{sell_by.isoformat()}",
            title="Selling deadline approaching",
            message=(
                f"Your {batch.quantity_kg.normalize():f} kg {batch.crop.name_en} batch must be "
                "sold within about "
                f"{hours} hour{'s' if hours != 1 else ''}."
            ),
            entity_type="produce_batch",
            entity_id=batch.id,
            produce_batch_id=batch.id,
            now=now,
        ):
            created += 1
    session.commit()
    return created
