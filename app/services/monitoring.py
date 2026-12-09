"""Continuous recommendation monitoring.

Deterministic services screen every change. The LangGraph agent is reinvoked only when a
material change (a better market, or an invalidated current recommendation) needs a new
grounded recommendation. Nothing here executes a sale, payment or booking.
"""

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.models import (
    AgentRun,
    Market,
    MonitoredRecommendation,
    MonitoringEvent,
    MonitoringJob,
    ProduceBatch,
    RecommendationRevision,
)
from app.models.monitoring import LIVE_STATUSES
from app.models.prices import MarketPriceObservation as Observation
from app.repositories.logistics import LogisticsRepository
from app.schemas.monitoring import (
    MonitorDetailResponse,
    MonitoringEventResponse,
    MonitorResponse,
    RecommendationSnapshot,
    RevisionResponse,
    StartMonitoringRequest,
)
from app.schemas.prices import key_text
from app.schemas.produce import utc
from app.schemas.recommendations import AgentConstraints
from app.services.agent_runs import AgentRuns, batch_facts, execute_run
from app.services.agent_runs import owned as owned_run
from app.services.decision_history import safe_record
from app.services.logistics import LogisticsService
from app.services.market_comparison import MarketComparisonService
from app.services.notification import safe_publish

logger = logging.getLogger(__name__)
CENT = Decimal("0.01")


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


def now_utc() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------- source versions


def source_versions(session, batch, market_ids, price_type, now) -> dict:
    """Latest known observation per market/source that the comparison could select.

    Only observations matching the batch crop, the monitored price type and exact grade are
    relevant; anything else never changes this fingerprint and never triggers evaluation.
    """
    rows = session.scalars(
        select(Observation)
        .where(
            Observation.crop_id == batch.crop_id,
            Observation.market_id.in_(market_ids),
            Observation.price_type == price_type,
            Observation.quality_key == key_text(batch.quality or ""),
        )
        .order_by(
            Observation.observed_at.desc(),
            Observation.imported_at.desc(),
            Observation.source_key,
            Observation.id,
        )
    ).all()
    observations: dict[str, dict[str, str]] = {market_id: {} for market_id in market_ids}
    for row in rows:
        if utc(row.observed_at) > now or utc(row.imported_at) > now:
            continue  # Not yet known; the comparison ignores it too.
        observations[row.market_id].setdefault(row.source_key, str(row.id))
    return {"observations": observations, "batch": batch_facts(batch)}


def versions_for(session, monitor, batch, now):
    versions = source_versions(
        session,
        batch,
        monitor.candidate_market_ids,
        monitor.constraints.get("price_type", "wholesale"),
        now,
    )
    return versions, digest(versions)


# --------------------------------------------------------------------------- persistence helpers


def add_event(session, monitor, kind, message, details=None, job_id=None, now=None):
    session.add(
        MonitoringEvent(
            id=uuid4(),
            monitor_id=monitor.id,
            job_id=job_id,
            kind=kind,
            message=message[:500],
            details=details or {},
            created_at=now or now_utc(),
        )
    )


def enqueue_job(session, monitor, reason, dedupe_key, trigger, max_attempts, now) -> UUID | None:
    """Insert a durable job once. A repeated trigger with the same key is ignored."""
    if session.scalar(select(MonitoringJob.id).where(MonitoringJob.dedupe_key == dedupe_key)):
        return None
    job_id = uuid4()
    try:
        with session.begin_nested():
            session.add(
                MonitoringJob(
                    id=job_id,
                    monitor_id=monitor.id,
                    reason=reason,
                    dedupe_key=dedupe_key,
                    status="pending",
                    attempts=0,
                    max_attempts=max_attempts,
                    available_at=now,
                    trigger=trigger,
                    created_at=now,
                    updated_at=now,
                )
            )
    except IntegrityError:
        return None
    return job_id


def finalize(session, monitor, status, kind, message, now, job_id=None, settings=None):
    monitor.status = status
    monitor.live_batch_id = None
    monitor.next_check_at = None
    monitor.ended_at = now
    monitor.updated_at = now
    monitor.version += 1
    session.execute(
        update(MonitoringJob)
        .where(MonitoringJob.monitor_id == monitor.id, MonitoringJob.status == "pending")
        .values(status="skipped", outcome="monitor_ended", updated_at=now)
    )
    session.execute(
        update(RecommendationRevision)
        .where(
            RecommendationRevision.monitor_id == monitor.id,
            RecommendationRevision.status == "proposed",
        )
        .values(status="superseded")
    )
    add_event(session, monitor, kind, message, job_id=job_id, now=now)
    if status in ("completed", "expired"):  # A farmer's own stop needs no alert.
        safe_publish(
            session,
            settings,
            user_id=monitor.farmer_id,
            category="monitoring_completed",
            dedupe_key=f"monitoring_completed:{monitor.id}",
            title="Monitoring finished" if status == "completed" else "Monitoring expired",
            message=f"{message} Final recommendation: "
            f"{monitor.current_recommendation['market_name']}.",
            entity_type="monitor",
            entity_id=monitor.id,
            produce_batch_id=monitor.produce_batch_id,
            now=now,
        )


def terminal_status(monitor, batch, now):
    """Monitoring never continues after the selling deadline or a finalized sale."""
    if batch is None:
        return "expired", "expired", "The produce batch is no longer available."
    if batch.status in ("sold", "reserved"):
        return (
            "completed",
            "completed",
            f"Batch marked {batch.status}; monitoring finished without further checks.",
        )
    if batch.status in ("archived", "expired"):
        return "expired", "expired", f"Batch {batch.status}; monitoring stopped."
    deadline = min(utc(monitor.monitor_until), utc(batch.sell_by))
    if now >= deadline:
        return "expired", "expired", "The monitoring deadline or hard selling deadline passed."
    return None


def snapshot_from_option(option, assessed_at, source, revision_id=None) -> dict:
    return RecommendationSnapshot(
        market_id=option.market_id,
        market_name=option.market_name,
        expected_net_proceeds_lkr=money(option.expected_net_proceeds_lkr),
        observation_id=option.price.observation_id,
        price_per_kg=option.price.price_per_kg,
        observed_at=option.price.observed_at,
        arrival_at=option.arrival_at,
        assessed_at=assessed_at,
        source=source,
        revision_id=revision_id,
    ).model_dump(mode="json")


# --------------------------------------------------------------------------- response mapping


def revision_response(row) -> RevisionResponse:
    return RevisionResponse(
        id=row.id,
        number=row.number,
        status=row.status,
        trigger_reason=row.trigger_reason,
        previous=row.previous,
        proposed=row.proposed,
        baseline_net_lkr=row.baseline_net_lkr,
        improvement_lkr=row.improvement_lkr,
        improvement_pct=row.improvement_pct,
        explanation=row.explanation,
        reasoning_source=row.reasoning_source,
        agent_run_id=row.agent_run_id,
        created_at=utc(row.created_at),
        decided_at=utc(row.decided_at) if row.decided_at else None,
    )


def monitor_fields(session, row) -> dict:
    batch = session.get(ProduceBatch, row.produce_batch_id)
    pending = session.scalar(
        select(RecommendationRevision)
        .where(
            RecommendationRevision.monitor_id == row.id,
            RecommendationRevision.status == "proposed",
        )
        .order_by(RecommendationRevision.number.desc())
        .limit(1)
    )
    return dict(
        id=row.id,
        produce_batch_id=row.produce_batch_id,
        original_run_id=row.original_run_id,
        crop_id=batch.crop_id,
        quantity_kg=batch.quantity_kg,
        status=row.status,
        version=row.version,
        data_status=row.data_status,
        candidate_market_ids=row.candidate_market_ids,
        monitor_until=utc(row.monitor_until),
        check_interval_minutes=row.check_interval_minutes,
        min_improvement_lkr=row.min_improvement_lkr,
        min_improvement_pct=row.min_improvement_pct,
        last_checked_at=utc(row.last_checked_at) if row.last_checked_at else None,
        next_check_at=utc(row.next_check_at) if row.next_check_at else None,
        current_recommendation=row.current_recommendation,
        pending_revision=revision_response(pending) if pending else None,
        consecutive_failures=row.consecutive_failures,
        created_at=utc(row.created_at),
        updated_at=utc(row.updated_at),
        ended_at=utc(row.ended_at) if row.ended_at else None,
    )


def monitor_response(session, row) -> MonitorResponse:
    return MonitorResponse(**monitor_fields(session, row))


def monitor_detail(session, row) -> MonitorDetailResponse:
    events = session.scalars(
        select(MonitoringEvent)
        .where(MonitoringEvent.monitor_id == row.id)
        .order_by(MonitoringEvent.created_at.desc(), MonitoringEvent.id)
        .limit(200)
    ).all()
    revisions = session.scalars(
        select(RecommendationRevision)
        .where(RecommendationRevision.monitor_id == row.id)
        .order_by(RecommendationRevision.number.desc())
    ).all()
    return MonitorDetailResponse(
        **monitor_fields(session, row),
        events=[
            MonitoringEventResponse(
                id=event.id,
                kind=event.kind,
                message=event.message,
                details=event.details or {},
                created_at=utc(event.created_at),
            )
            for event in events
        ],
        revisions=[revision_response(revision) for revision in revisions],
    )


def owned_monitor(session, farmer_id, id, lock=False):
    query = (
        select(MonitoredRecommendation)
        .where(MonitoredRecommendation.id == id, MonitoredRecommendation.farmer_id == farmer_id)
        .execution_options(populate_existing=True)
    )
    row = session.scalar(query.with_for_update() if lock else query)
    if row is None:
        raise HTTPException(404)
    return row


# --------------------------------------------------------------------------- farmer operations


class MonitoringService:
    def __init__(self, session, settings):
        self.session, self.settings = session, settings

    def start(self, farmer_id, data: StartMonitoringRequest):
        session, now = self.session, now_utc()
        run = owned_run(session, farmer_id, data.agent_run_id)
        recommendation = run.state.get("recommendation")
        comparison = run.state.get("comparison") or {}
        if run.status != "completed" or run.approval == "rejected" or not recommendation:
            raise HTTPException(409)
        batch = session.get(ProduceBatch, run.produce_batch_id)
        if batch is None or batch.farmer_id != farmer_id:
            raise HTTPException(404)
        sell_by = utc(batch.sell_by)
        if batch.status != "available" or sell_by <= now:
            raise HTTPException(409)
        until = utc(data.monitor_until) if data.monitor_until else sell_by
        if until <= now or until > sell_by:
            raise HTTPException(422)
        if session.scalar(
            select(MonitoredRecommendation.id).where(
                MonitoredRecommendation.live_batch_id == batch.id
            )
        ):
            raise HTTPException(409)
        constraints = AgentConstraints.model_validate(run.state["constraints"])
        market_ids = constraints.market_ids or sorted(
            {row["market_id"] for row in comparison.get("eligible", [])}
            | {row["market_id"] for row in comparison.get("excluded", [])}
        )
        if not market_ids:
            raise HTTPException(409)
        top = (comparison.get("eligible") or [{}])[0]
        if top.get("market_id") != recommendation["market_id"]:
            raise HTTPException(409)
        interval = data.check_interval_minutes or self.settings.monitoring_check_interval_minutes
        monitor = MonitoredRecommendation(
            id=uuid4(),
            farmer_id=farmer_id,
            produce_batch_id=batch.id,
            original_run_id=run.id,
            live_batch_id=batch.id,
            status="active",
            version=0,
            constraints=constraints.model_dump(mode="json"),
            candidate_market_ids=list(market_ids),
            monitor_until=until,
            check_interval_minutes=interval,
            min_improvement_lkr=money(
                data.min_improvement_lkr
                if data.min_improvement_lkr is not None
                else self.settings.monitoring_min_improvement_lkr
            ),
            min_improvement_pct=Decimal(
                str(
                    data.min_improvement_pct
                    if data.min_improvement_pct is not None
                    else self.settings.monitoring_min_improvement_pct
                )
            ),
            last_checked_at=None,
            next_check_at=now + timedelta(minutes=interval),
            source_versions={},
            source_fingerprint="",
            current_recommendation=RecommendationSnapshot(
                market_id=recommendation["market_id"],
                market_name=recommendation["market_name"],
                expected_net_proceeds_lkr=money(recommendation["expected_net_proceeds_lkr"]),
                observation_id=top.get("price", {}).get("observation_id"),
                price_per_kg=top.get("price", {}).get("price_per_kg"),
                observed_at=top.get("price", {}).get("observed_at"),
                arrival_at=top.get("arrival_at"),
                assessed_at=comparison.get("assessed_at"),
                source="original_run",
            ).model_dump(mode="json"),
            data_status="ok",
            consecutive_failures=0,
            created_at=now,
            updated_at=now,
        )
        # Fingerprint the data the original run saw (as of its assessment), so that a price
        # imported after the run but before monitoring started still triggers re-evaluation.
        assessed = comparison.get("assessed_at")
        basis = datetime.fromisoformat(assessed.replace("Z", "+00:00")) if assessed else now
        monitor.source_versions, monitor.source_fingerprint = versions_for(
            session, monitor, batch, min(utc(basis), now)
        )
        session.add(monitor)
        try:
            session.flush()
        except IntegrityError:
            session.rollback()
            raise HTTPException(409) from None
        add_event(
            session,
            monitor,
            "started",
            f"Monitoring started for {recommendation['market_name']} until the deadline.",
            {"interval_minutes": interval},
            now=now,
        )
        session.commit()
        return monitor

    def list(self, farmer_id, status=None):
        query = select(MonitoredRecommendation).where(
            MonitoredRecommendation.farmer_id == farmer_id
        )
        if status:
            query = query.where(MonitoredRecommendation.status == status)
        return self.session.scalars(
            query.order_by(MonitoredRecommendation.created_at.desc()).limit(100)
        ).all()

    def _guard(self, monitor, version):
        if monitor.version != version:
            raise HTTPException(409)

    def pause(self, farmer_id, id, version):
        session, now = self.session, now_utc()
        monitor = owned_monitor(session, farmer_id, id, lock=True)
        if monitor.status == "paused":
            return monitor
        self._guard(monitor, version)
        if monitor.status != "active":
            raise HTTPException(409)
        monitor.status, monitor.next_check_at = "paused", None
        monitor.updated_at, monitor.version = now, monitor.version + 1
        session.execute(
            update(MonitoringJob)
            .where(MonitoringJob.monitor_id == monitor.id, MonitoringJob.status == "pending")
            .values(status="skipped", outcome="paused", updated_at=now)
        )
        add_event(session, monitor, "paused", "Monitoring paused by the farmer.", now=now)
        session.commit()
        return monitor

    def resume(self, farmer_id, id, version):
        session, now = self.session, now_utc()
        monitor = owned_monitor(session, farmer_id, id, lock=True)
        if monitor.status == "active":
            return monitor
        self._guard(monitor, version)
        if monitor.status != "paused":
            raise HTTPException(409)
        batch = session.get(ProduceBatch, monitor.produce_batch_id)
        terminal = terminal_status(monitor, batch, now)
        if terminal:
            finalize(session, monitor, *terminal, now, settings=self.settings)
            session.commit()
            raise HTTPException(409)
        monitor.status, monitor.next_check_at = "active", now
        monitor.updated_at, monitor.version = now, monitor.version + 1
        add_event(session, monitor, "resumed", "Monitoring resumed; a check is due now.", now=now)
        session.commit()
        return monitor

    def stop(self, farmer_id, id, version):
        session, now = self.session, now_utc()
        monitor = owned_monitor(session, farmer_id, id, lock=True)
        if monitor.status == "cancelled":
            return monitor
        self._guard(monitor, version)
        if monitor.status not in LIVE_STATUSES:
            raise HTTPException(409)
        finalize(
            session,
            monitor,
            "cancelled",
            "stopped",
            "Monitoring stopped by the farmer. No further evaluations will run.",
            now,
        )
        session.commit()
        return monitor

    def request_check(self, farmer_id, id):
        session, now = self.session, now_utc()
        monitor = owned_monitor(session, farmer_id, id, lock=True)
        if monitor.status != "active":
            raise HTTPException(409)
        existing = session.scalar(
            select(MonitoringJob.id).where(
                MonitoringJob.monitor_id == monitor.id,
                MonitoringJob.status.in_(("pending", "running")),
            )
        )
        if existing:
            return existing, False
        job_id = enqueue_job(
            session,
            monitor,
            "manual",
            f"manual:{monitor.id}:{uuid4()}",
            {"requested_by": "farmer"},
            self.settings.monitoring_max_attempts,
            now,
        )
        session.commit()
        return job_id, True

    def decide(self, farmer_id, monitor_id, revision_id, action):
        session, now = self.session, now_utc()
        monitor = owned_monitor(session, farmer_id, monitor_id, lock=True)
        revision = session.scalar(
            select(RecommendationRevision)
            .where(
                RecommendationRevision.id == revision_id,
                RecommendationRevision.monitor_id == monitor.id,
            )
            .execution_options(populate_existing=True)
        )
        if revision is None:
            raise HTTPException(404)
        desired = "accepted" if action == "accept" else "rejected"
        if revision.status == desired:
            return monitor
        if revision.status != "proposed" or monitor.status not in LIVE_STATUSES:
            raise HTTPException(409)
        proposed = revision.proposed
        if action == "accept":
            batch = session.get(ProduceBatch, monitor.produce_batch_id)
            if terminal_status(monitor, batch, now):
                raise HTTPException(409)
            market = session.get(Market, proposed["market_id"])
            observed = proposed.get("observed_at")
            if market is None or not market.active or not batch.crop.active or not observed:
                raise HTTPException(409)
            observed_at = datetime.fromisoformat(observed.replace("Z", "+00:00"))
            if (now - observed_at).total_seconds() > self.settings.price_stale_after_hours * 3600:
                raise HTTPException(409)
            if revision.source_versions.get("batch") != batch_facts(batch):
                raise HTTPException(409)
            monitor.current_recommendation = {
                **proposed,
                "source": "revision",
                "revision_id": str(revision.id),
            }
            message = (
                f"Farmer accepted revision {revision.number}: {proposed['market_name']} "
                "is now the current recommendation. No sale or booking was made."
            )
        else:
            message = (
                f"Farmer rejected revision {revision.number}; "
                f"{monitor.current_recommendation['market_name']} remains current."
            )
        revision.status, revision.decided_at = desired, now
        monitor.version += 1
        monitor.updated_at = now
        add_event(
            session,
            monitor,
            f"revision_{desired}",
            message,
            {"revision_id": str(revision.id)},
            now=now,
        )
        session.commit()
        safe_record(session, revision=revision, decision=desired)
        return monitor


# --------------------------------------------------------------------------- triggers


def enqueue_price_changes(session, settings, observation_ids=None, now=None) -> int:
    """Queue evaluations for active monitors whose relevant source data changed.

    With observation_ids, only monitors matching those observations' crop, market, price
    type and grade are considered. Without them, every active monitor is scanned (fallback).
    """
    now = now or now_utc()
    monitors = session.scalars(
        select(MonitoredRecommendation).where(MonitoredRecommendation.status == "active")
    ).all()
    observations = (
        session.scalars(select(Observation).where(Observation.id.in_(observation_ids))).all()
        if observation_ids is not None
        else None
    )
    if observations is not None and not observations:
        return 0
    queued = 0
    for monitor in monitors:
        batch = session.get(ProduceBatch, monitor.produce_batch_id)
        if batch is None:
            continue
        if observations is not None and not any(
            row.crop_id == batch.crop_id
            and row.market_id in monitor.candidate_market_ids
            and row.price_type == monitor.constraints.get("price_type", "wholesale")
            and row.quality_key == key_text(batch.quality or "")
            for row in observations
        ):
            continue
        versions, fingerprint = versions_for(session, monitor, batch, now)
        if fingerprint == monitor.source_fingerprint:
            continue  # An older or duplicate report that does not change selectable data.
        if enqueue_job(
            session,
            monitor,
            "price_change",
            f"price:{monitor.id}:{fingerprint}",
            {"fingerprint": fingerprint},
            settings.monitoring_max_attempts,
            now,
        ):
            queued += 1
    session.commit()
    return queued


def enqueue_import(session_factory, settings, import_id) -> int:
    with session_factory() as session:
        ids = session.scalars(
            select(Observation.id).where(Observation.import_id == import_id)
        ).all()
        return enqueue_price_changes(session, settings, list(ids)) if ids else 0


# --------------------------------------------------------------------------- evaluation


class Evaluator:
    def __init__(self, application):
        self.app = application
        self.factory = application.state.session_factory
        self.settings = application.state.settings

    def comparison_service(self, session):
        # Manual/user-confirmed inputs only: provider route output is never retained.
        logistics = LogisticsService(
            LogisticsRepository(session),
            None,
            self.app.state.route_cache,
            self.settings.route_cache_ttl_seconds,
        )
        return MarketComparisonService(session, logistics, self.settings.price_stale_after_hours)

    async def evaluate(self, job_id) -> str:
        now = now_utc()
        with self.factory() as session:
            job = session.get(MonitoringJob, job_id)
            monitor = session.get(MonitoredRecommendation, job.monitor_id)
            if monitor is None or monitor.status != "active":
                return "skipped_inactive"
            batch = session.get(ProduceBatch, monitor.produce_batch_id)
            terminal = terminal_status(monitor, batch, now)
            if terminal:
                finalize(session, monitor, *terminal, now, job_id=job.id, settings=self.settings)
                session.commit()
                return f"stopped_{terminal[0]}"
            versions, fingerprint = versions_for(session, monitor, batch, now)
            changed = fingerprint != monitor.source_fingerprint
            if job.reason == "price_change" and not changed:
                return "skipped_no_relevant_change"
            constraints = AgentConstraints.model_validate(monitor.constraints)
            result = await self.comparison_service(session).compare(
                monitor.farmer_id, constraints, persist=False
            )
            monitor.last_checked_at = now
            monitor.next_check_at = now + timedelta(minutes=monitor.check_interval_minutes)
            monitor.source_versions, monitor.source_fingerprint = versions, fingerprint
            monitor.consecutive_failures = 0
            monitor.updated_at = now
            # Periodic checks only write timeline entries when something actually changes.
            noisy = job.reason != "periodic" or changed
            if not result.eligible:
                if monitor.data_status != "unavailable":
                    monitor.data_status = "unavailable"
                    add_event(
                        session,
                        monitor,
                        "data_unavailable",
                        "No candidate market currently has fresh, complete data. The current "
                        "recommendation is kept; no figures were invented.",
                        {"exclusions": sorted({row.code for row in result.excluded})},
                        job_id=job.id,
                        now=now,
                    )
                    safe_publish(
                        session,
                        self.settings,
                        user_id=monitor.farmer_id,
                        category="data_unavailable",
                        dedupe_key=f"data_unavailable:{monitor.id}:{job.id}",
                        title="Market data unavailable",
                        message="No candidate market currently has fresh, complete price and "
                        "transport data. Your current recommendation "
                        f"({monitor.current_recommendation['market_name']}) is kept.",
                        entity_type="monitor",
                        entity_id=monitor.id,
                        produce_batch_id=monitor.produce_batch_id,
                        now=now,
                    )
                session.commit()
                return "data_unavailable"
            if monitor.data_status == "unavailable":
                monitor.data_status = "ok"
                add_event(
                    session,
                    monitor,
                    "data_restored",
                    "Fresh comparison data is available again.",
                    job_id=job.id,
                    now=now,
                )
            current = monitor.current_recommendation
            top = result.eligible[0]
            current_option = next(
                (row for row in result.eligible if row.market_id == current["market_id"]), None
            )
            if top.market_id == current["market_id"]:
                if noisy:
                    add_event(
                        session,
                        monitor,
                        "evaluated",
                        f"{top.market_name} still ranks first "
                        f"(estimated net LKR {money(top.expected_net_proceeds_lkr)}).",
                        {"reason": job.reason},
                        job_id=job.id,
                        now=now,
                    )
                session.commit()
                return "no_change"
            invalid = current_option is None
            baseline = money(
                current["expected_net_proceeds_lkr"]
                if invalid
                else current_option.expected_net_proceeds_lkr
            )
            new_net = money(top.expected_net_proceeds_lkr)
            improvement = new_net - baseline
            pct = (
                (improvement / baseline * 100).quantize(Decimal("0.001")) if baseline > 0 else None
            )
            material = invalid or (
                improvement >= monitor.min_improvement_lkr
                and (pct is None or pct >= monitor.min_improvement_pct)
            )
            if not material:
                if noisy:
                    add_event(
                        session,
                        monitor,
                        "below_threshold",
                        f"{top.market_name} is ahead by LKR {improvement}, below the "
                        "configured minimum improvement; no update proposed.",
                        {"improvement_lkr": str(improvement), "reason": job.reason},
                        job_id=job.id,
                        now=now,
                    )
                session.commit()
                return "below_threshold"
            rev_fingerprint = digest(
                {
                    "market": top.market_id,
                    "net": str(new_net),
                    "observation": str(top.price.observation_id),
                    "baseline_market": current["market_id"],
                    "baseline_source": current.get("revision_id") or "original",
                }
            )
            if session.scalar(
                select(RecommendationRevision.id).where(
                    RecommendationRevision.monitor_id == monitor.id,
                    RecommendationRevision.fingerprint == rev_fingerprint,
                )
            ):
                session.commit()
                return "duplicate_revision"
            proposal = dict(
                monitor_id=monitor.id,
                farmer_id=monitor.farmer_id,
                version=monitor.version,
                constraints=constraints,
                previous=dict(current),
                proposed=snapshot_from_option(top, result.assessed_at, "revision"),
                baseline=baseline,
                improvement=improvement,
                pct=pct,
                fingerprint=rev_fingerprint,
                versions=versions,
                comparison=result.model_dump(mode="json"),
                invalid_reason=next(
                    (row.code for row in result.excluded if row.market_id == current["market_id"]),
                    None,
                )
                if invalid
                else None,
                reason=job.reason,
                top_market=top.market_id,
            )
            session.commit()

        explanation, source, run_id = await self.reason(proposal)

        with self.factory() as session:
            monitor = session.scalar(
                select(MonitoredRecommendation)
                .where(MonitoredRecommendation.id == proposal["monitor_id"])
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if monitor.status != "active":
                return "discarded_inactive"  # Stopped/paused while reasoning ran.
            session.execute(
                update(RecommendationRevision)
                .where(
                    RecommendationRevision.monitor_id == monitor.id,
                    RecommendationRevision.status == "proposed",
                )
                .values(status="superseded")
            )
            number = (
                session.scalar(
                    select(func.max(RecommendationRevision.number)).where(
                        RecommendationRevision.monitor_id == monitor.id
                    )
                )
                or 0
            ) + 1
            revision = RecommendationRevision(
                id=uuid4(),
                monitor_id=monitor.id,
                job_id=job_id,
                agent_run_id=run_id,
                number=number,
                fingerprint=proposal["fingerprint"],
                status="proposed",
                trigger_reason=proposal["reason"],
                previous=proposal["previous"],
                proposed=proposal["proposed"],
                baseline_net_lkr=proposal["baseline"],
                improvement_lkr=proposal["improvement"],
                improvement_pct=proposal["pct"],
                explanation=explanation[:1000],
                reasoning_source=source,
                comparison=proposal["comparison"],
                source_versions=proposal["versions"],
                created_at=now_utc(),
            )
            session.add(revision)
            add_event(
                session,
                monitor,
                "revision_proposed",
                f"Revision {number}: {proposal['proposed']['market_name']} "
                f"(LKR {proposal['proposed']['expected_net_proceeds_lkr']}) vs "
                f"{proposal['previous']['market_name']} (LKR {proposal['baseline']}).",
                {
                    "revision_id": str(revision.id),
                    "old_net_lkr": str(proposal["baseline"]),
                    "new_net_lkr": proposal["proposed"]["expected_net_proceeds_lkr"],
                    "reasoning_source": source,
                },
                job_id=job_id,
            )
            safe_publish(
                session,
                self.settings,
                user_id=monitor.farmer_id,
                category="better_market",
                dedupe_key=f"better_market:{monitor.id}:{proposal['fingerprint']}",
                title="Better market detected",
                message=f"{proposal['proposed']['market_name']} now estimates LKR "
                f"{proposal['proposed']['expected_net_proceeds_lkr']} vs LKR "
                f"{proposal['baseline']} "
                f"at {proposal['previous']['market_name']}. Review the updated recommendation.",
                entity_type="monitor",
                entity_id=monitor.id,
                produce_batch_id=monitor.produce_batch_id,
            )
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return "duplicate_revision"
            safe_record(session, revision=revision)
        return "revision_proposed"

    async def reason(self, proposal):
        """Reinvoke the agent for a material change; fall back to grounded deterministic text."""
        previous, proposed = proposal["previous"], proposal["proposed"]
        text = (
            f"{proposed['market_name']} now ranks first with estimated net proceeds of LKR "
            f"{proposed['expected_net_proceeds_lkr']}, compared with LKR {proposal['baseline']} "
            f"at {previous['market_name']} under the same transport and loss assumptions."
        )
        if proposal["invalid_reason"]:
            text += (
                f" {previous['market_name']} is no longer eligible "
                f"({proposal['invalid_reason'].replace('_', ' ')})."
            )
        text += " Figures are recorded-price scenarios, not guaranteed selling prices."
        if not self.settings.monitoring_reinvoke_agent:
            return text, "deterministic", None
        run_id = None
        try:
            with self.factory() as session:
                run = AgentRuns(session, self.settings).create(
                    proposal["farmer_id"], proposal["constraints"], origin="monitoring"
                )
                run_id = run.id
            await execute_run(self.app, run_id, notify=False)
            with self.factory() as session:
                run = session.get(AgentRun, run_id)
                recommendation = run.state.get("recommendation") if run else None
                if (
                    run
                    and run.status == "completed"
                    and recommendation
                    and recommendation["market_id"] == proposal["top_market"]
                ):
                    return f"{text} {recommendation['explanation']}", "agent", run_id
        except Exception:
            logger.warning("Monitoring agent reinvocation unavailable; deterministic fallback")
        return text, "deterministic", run_id
