"""Recommendation history and farmer-reported outcomes.

Snapshots copy what was recommended at the time (assumptions and calculated values) and are
never updated afterwards. Decisions and reported outcomes are stored separately, and every
change is written to an audit trail. Feedback is stored for the farmer's records and for
evaluating recommendation quality; nothing here retrains or adapts the agent.
"""

import hashlib
import json
import logging
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select

from app.models import (
    AgentRun,
    Crop,
    DecisionEvent,
    DecisionRecord,
    Market,
    MonitoredRecommendation,
    RecommendationRevision,
    SaleOutcome,
)
from app.schemas.prices import SL
from app.schemas.produce import utc
from app.services.net_return import gross_revenue, money, net_proceeds, total_cost

logger = logging.getLogger(__name__)
DISCLOSURE = (
    "Reported outcomes are stored for your records and for evaluating recommendations. "
    "The recommendation agent does not learn from them automatically."
)


def now_utc() -> datetime:
    return datetime.now(UTC)


def snapshot_hash(snapshot: dict) -> str:
    return hashlib.sha256(
        json.dumps(snapshot, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def parse_time(value):
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def build_snapshot(comparison: dict, constraints: dict, batch: dict, explanation: str | None):
    top = comparison["eligible"][0]
    price = top.get("price") or {}
    return {
        "formula_version": comparison.get("formula_version"),
        "assessed_at": comparison.get("assessed_at"),
        "currency": comparison.get("currency", "LKR"),
        "price_type": comparison.get("price_type"),
        "quality": comparison.get("quality"),
        "price_max_age_hours": comparison.get("price_max_age_hours"),
        "constraints": constraints,
        "batch": batch,
        "recommended": {
            "market_id": top["market_id"],
            "market_name": top["market_name"],
            "rank": top.get("rank", 1),
            "arrival_at": top.get("arrival_at"),
            "arrival_source": top.get("arrival_source"),
            "quantity_basis": top.get("quantity_basis"),
            "expected_saleable_quantity_kg": top.get("expected_saleable_quantity_kg"),
            "price_per_kg": price.get("price_per_kg"),
            "price_observation_id": price.get("observation_id"),
            "price_observed_at": price.get("observed_at"),
            "price_source_name": price.get("source_name"),
            "expected_gross_revenue_lkr": top.get("expected_gross_revenue_lkr"),
            "transport_cost_lkr": top.get("transport_cost_lkr"),
            "additional_market_cost_lkr": top.get("additional_market_cost_lkr"),
            "total_cost_lkr": top.get("total_cost_lkr"),
            "expected_net_proceeds_lkr": top["expected_net_proceeds_lkr"],
            "assumptions": top.get("assumptions", []),
        },
        "alternatives": [
            {
                "market_id": row["market_id"],
                "market_name": row["market_name"],
                "rank": row.get("rank"),
                "expected_net_proceeds_lkr": row["expected_net_proceeds_lkr"],
            }
            for row in comparison["eligible"][1:]
        ],
        "excluded": [
            {"market_id": row["market_id"], "market_name": row["market_name"], "code": row["code"]}
            for row in comparison.get("excluded", [])
        ],
        "assumptions": comparison.get("assumptions", []),
        "explanation": explanation,
    }


def add_event(session, record, kind, actor="system", details=None, at=None):
    session.add(
        DecisionEvent(
            id=uuid4(),
            record_id=record.id,
            kind=kind,
            actor=actor,
            details=details or {},
            created_at=at or now_utc(),
        )
    )


def _create(session, *, farmer_id, batch_id, source, snapshot, at, **refs):
    batch = snapshot["batch"]
    crop = session.get(Crop, batch.get("crop_id"))
    record = DecisionRecord(
        id=uuid4(),
        farmer_id=farmer_id,
        produce_batch_id=batch_id,
        source_type=source,
        crop_id=batch.get("crop_id"),
        crop_name=crop.name_en if crop else batch.get("crop_id"),
        quantity_kg=Decimal(str(batch.get("quantity_kg"))),
        recommended_market_id=snapshot["recommended"]["market_id"],
        recommended_market_name=snapshot["recommended"]["market_name"],
        estimated_net_lkr=money(Decimal(str(snapshot["recommended"]["expected_net_proceeds_lkr"]))),
        recommended_at=parse_time(snapshot["assessed_at"]) or at,
        snapshot=snapshot,
        snapshot_sha256=snapshot_hash(snapshot),
        captured_at=now_utc(),
        decision="pending",
        updated_at=now_utc(),
        **refs,
    )
    session.add(record)
    session.flush()
    add_event(session, record, "recommendation_recorded", details={"source": source}, at=at)
    return record


def capture_run(session, run) -> DecisionRecord | None:
    """Snapshot a completed, farmer-requested run (idempotent)."""
    existing = session.scalar(select(DecisionRecord).where(DecisionRecord.agent_run_id == run.id))
    if existing or run.origin != "farmer" or run.status != "completed":
        return existing
    state = run.state
    comparison, recommendation = state.get("comparison"), state.get("recommendation")
    if not comparison or not recommendation or not comparison.get("eligible"):
        return None
    batch = state.get("batch_facts") or {}
    if not batch.get("crop_id"):
        return None
    snapshot = build_snapshot(
        comparison, state.get("constraints") or {}, batch, recommendation.get("explanation")
    )
    return _create(
        session,
        farmer_id=run.farmer_id,
        batch_id=run.produce_batch_id,
        source="agent_run",
        snapshot=snapshot,
        at=utc(run.updated_at),
        agent_run_id=run.id,
    )


def _record_for_snapshot_source(session, monitor, previous: dict):
    if previous.get("source") == "revision" and previous.get("revision_id"):
        return session.scalar(
            select(DecisionRecord).where(
                DecisionRecord.revision_id == UUID(str(previous["revision_id"]))
            )
        )
    return session.scalar(
        select(DecisionRecord).where(DecisionRecord.agent_run_id == monitor.original_run_id)
    )


def capture_revision(session, revision) -> DecisionRecord | None:
    existing = session.scalar(
        select(DecisionRecord).where(DecisionRecord.revision_id == revision.id)
    )
    if existing:
        return existing
    monitor = session.get(MonitoredRecommendation, revision.monitor_id)
    comparison = revision.comparison or {}
    if monitor is None or not comparison.get("eligible"):
        return None
    batch = (revision.source_versions or {}).get("batch") or {}
    if not batch.get("crop_id"):
        return None
    previous = _record_for_snapshot_source(session, monitor, revision.previous or {})
    snapshot = build_snapshot(comparison, monitor.constraints, batch, revision.explanation)
    snapshot["revision"] = {
        "number": revision.number,
        "trigger_reason": revision.trigger_reason,
        "previous_market_id": revision.previous.get("market_id"),
        "previous_market_name": revision.previous.get("market_name"),
        "baseline_net_lkr": str(revision.baseline_net_lkr),
        "improvement_lkr": str(revision.improvement_lkr),
        "reasoning_source": revision.reasoning_source,
    }
    return _create(
        session,
        farmer_id=monitor.farmer_id,
        batch_id=monitor.produce_batch_id,
        source="monitor_revision",
        snapshot=snapshot,
        at=utc(revision.created_at),
        revision_id=revision.id,
        monitor_id=monitor.id,
        previous_record_id=previous.id if previous else None,
    )


def set_decision(session, record, decision, *, actor="farmer", at=None, note=None, origin=None):
    if record.decision == decision:
        return False
    at = at or now_utc()
    before = record.decision
    record.decision, record.decided_at, record.updated_at = decision, at, now_utc()
    if note is not None:
        record.decision_note = note
    add_event(
        session,
        record,
        f"decision_{decision}",
        actor=actor,
        details={"from": before, "to": decision, **({"via": origin} if origin else {})}
        | ({"note": note} if note else {}),
        at=at,
    )
    if decision == "accepted" and record.previous_record_id:
        previous = session.get(DecisionRecord, record.previous_record_id)
        if previous and previous.superseded_by_id is None:
            previous.superseded_by_id, previous.updated_at = record.id, now_utc()
            add_event(
                session,
                previous,
                "superseded",
                details={"by_record_id": str(record.id), "reason": "updated_recommendation"},
                at=at,
            )
    return True


def sync_farmer(session, farmer_id) -> None:
    """Capture any missing snapshots and mirror decisions made through existing flows."""
    runs = session.scalars(
        select(AgentRun).where(
            AgentRun.farmer_id == farmer_id,
            AgentRun.status == "completed",
            AgentRun.origin == "farmer",
        )
    ).all()
    for run in runs:
        record = capture_run(session, run)
        if record and run.approval in ("accepted", "rejected") and record.decision == "pending":
            set_decision(session, record, run.approval, at=utc(run.updated_at), origin="run")
    revisions = session.scalars(
        select(RecommendationRevision)
        .join(
            MonitoredRecommendation, MonitoredRecommendation.id == RecommendationRevision.monitor_id
        )
        .where(MonitoredRecommendation.farmer_id == farmer_id)
        .order_by(RecommendationRevision.number)
    ).all()
    for revision in revisions:
        record = capture_revision(session, revision)
        if record is None:
            continue
        if revision.status in ("accepted", "rejected") and record.decision == "pending":
            set_decision(
                session,
                record,
                revision.status,
                at=utc(revision.decided_at) if revision.decided_at else None,
                origin="monitoring",
            )
        elif revision.status == "superseded" and record.superseded_by_id is None:
            newer = session.scalar(
                select(DecisionRecord)
                .join(
                    RecommendationRevision, RecommendationRevision.id == DecisionRecord.revision_id
                )
                .where(
                    RecommendationRevision.monitor_id == revision.monitor_id,
                    RecommendationRevision.number > revision.number,
                )
                .order_by(RecommendationRevision.number)
                .limit(1)
            )
            if newer:
                record.superseded_by_id, record.updated_at = newer.id, now_utc()
                add_event(
                    session,
                    record,
                    "superseded",
                    details={"by_record_id": str(newer.id), "reason": "newer_proposal"},
                )
    session.commit()


def safe_record(session, *, run=None, revision=None, decision=None) -> None:
    """Hook for existing flows. History failures never break recommendations or monitoring."""
    try:
        record = (
            capture_run(session, run) if run is not None else capture_revision(session, revision)
        )
        if record is not None and decision:
            set_decision(
                session, record, decision, origin="run" if run is not None else "monitoring"
            )
        session.commit()
    except Exception as exc:
        session.rollback()
        logger.warning("Decision history capture failed", extra={"error_type": type(exc).__name__})


# --------------------------------------------------------------------------- outcomes


def outcome_values(record, outcome) -> dict:
    """Actual figures are calculated only from farmer-reported values; estimates stay separate."""
    if outcome is None:
        return {
            "status": "not_recorded",
            "missing_fields": [],
            "actual_gross_lkr": None,
            "actual_total_cost_lkr": None,
            "actual_net_lkr": None,
            "difference_lkr": None,
            "difference_pct": None,
            "followed_recommendation": None,
        }
    fields = {
        "sold_at": outcome.sold_at,
        "market": outcome.market_id or outcome.market_name_other,
        "quantity_sold_kg": outcome.quantity_sold_kg,
        "price_per_kg": outcome.price_per_kg,
        "transport_cost_lkr": outcome.transport_cost_lkr,
    }
    missing = [name for name, value in fields.items() if value is None]
    gross = cost = net = diff = pct = None
    if None not in (outcome.quantity_sold_kg, outcome.price_per_kg, outcome.transport_cost_lkr):
        gross = gross_revenue(outcome.quantity_sold_kg, outcome.price_per_kg)
        cost = total_cost(outcome.transport_cost_lkr, outcome.other_costs_lkr or Decimal(0))
        net = net_proceeds(gross, cost)
        diff = net - record.estimated_net_lkr
        if record.estimated_net_lkr > 0:
            pct = (diff / record.estimated_net_lkr * 100).quantize(Decimal("0.01"))
    followed = None
    if outcome.market_id:
        followed = outcome.market_id == record.recommended_market_id
    elif outcome.market_name_other:
        followed = False
    return {
        "status": "complete" if not missing else "incomplete",
        "missing_fields": missing,
        "actual_gross_lkr": gross,
        "actual_total_cost_lkr": cost,
        "actual_net_lkr": net,
        "difference_lkr": diff,
        "difference_pct": pct,
        "followed_recommendation": followed,
    }


class DecisionHistory:
    def __init__(self, session):
        self.session = session

    def owned(self, farmer_id, id, lock=False) -> DecisionRecord:
        query = select(DecisionRecord).where(
            DecisionRecord.id == id, DecisionRecord.farmer_id == farmer_id
        )
        record = self.session.scalar(query.with_for_update() if lock else query)
        if record is None:
            raise HTTPException(404)
        return record

    def outcome_for(self, record) -> SaleOutcome | None:
        return self.session.scalar(select(SaleOutcome).where(SaleOutcome.record_id == record.id))

    def page(
        self,
        farmer_id,
        *,
        crop_id=None,
        market_id=None,
        date_from=None,
        date_to=None,
        decision=None,
        outcome_status=None,
        page=1,
        page_size=20,
    ):
        sync_farmer(self.session, farmer_id)
        query = select(DecisionRecord).where(DecisionRecord.farmer_id == farmer_id)
        if crop_id:
            query = query.where(DecisionRecord.crop_id == crop_id)
        if market_id:
            # Matches the recommended market or the market where the farmer reported selling.
            reported = select(SaleOutcome.record_id).where(SaleOutcome.market_id == market_id)
            query = query.where(
                (DecisionRecord.recommended_market_id == market_id)
                | DecisionRecord.id.in_(reported)
            )
        if date_from:
            query = query.where(
                DecisionRecord.recommended_at
                >= datetime.combine(date_from, time(), SL).astimezone(UTC)
            )
        if date_to:
            query = query.where(
                DecisionRecord.recommended_at
                < datetime.combine(date_to + timedelta(days=1), time(), SL).astimezone(UTC)
            )
        if decision:
            query = query.where(DecisionRecord.decision == decision)
        if outcome_status:
            with_outcome = select(SaleOutcome.record_id)
            if outcome_status == "not_recorded":
                query = query.where(DecisionRecord.id.not_in(with_outcome))
            else:
                complete = select(SaleOutcome.record_id).where(
                    SaleOutcome.sold_at.is_not(None),
                    (SaleOutcome.market_id.is_not(None))
                    | (SaleOutcome.market_name_other.is_not(None)),
                    SaleOutcome.quantity_sold_kg.is_not(None),
                    SaleOutcome.price_per_kg.is_not(None),
                    SaleOutcome.transport_cost_lkr.is_not(None),
                )
                query = query.where(
                    DecisionRecord.id.in_(complete)
                    if outcome_status == "complete"
                    else DecisionRecord.id.in_(with_outcome) & DecisionRecord.id.not_in(complete)
                )
        total = self.session.scalar(select(func.count()).select_from(query.subquery()))
        rows = self.session.scalars(
            query.order_by(DecisionRecord.recommended_at.desc(), DecisionRecord.id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return rows, total

    def events(self, record):
        return self.session.scalars(
            select(DecisionEvent)
            .where(DecisionEvent.record_id == record.id)
            .order_by(DecisionEvent.created_at, DecisionEvent.id)
        ).all()

    def mark_modified(self, farmer_id, id, note):
        record = self.owned(farmer_id, id, lock=True)
        if record.decision == "modified":
            return record
        if record.superseded_by_id is not None and record.decision == "pending":
            raise HTTPException(409)
        set_decision(self.session, record, "modified", note=note, origin="history")
        self.session.commit()
        return record

    def save_outcome(self, farmer_id, id, data):
        session, now = self.session, now_utc()
        record = self.owned(farmer_id, id, lock=True)
        outcome = self.outcome_for(record)
        if outcome is None:
            if data.expected_version not in (None, 0):
                raise HTTPException(409)
            other = session.scalar(
                select(SaleOutcome.id).where(
                    SaleOutcome.produce_batch_id == record.produce_batch_id
                )
            )
            if other:
                raise HTTPException(409)  # The batch's sale is already reported elsewhere.
        elif data.expected_version != outcome.version:
            raise HTTPException(409)
        batch = record.snapshot.get("batch", {})
        if data.quantity_sold_kg is not None and data.quantity_sold_kg > record.quantity_kg:
            raise HTTPException(422)
        harvested = parse_time(batch.get("harvested_at"))
        if data.sold_at is not None:
            if utc(data.sold_at) > now + timedelta(minutes=5):
                raise HTTPException(422)
            if harvested and utc(data.sold_at) < utc(harvested):
                raise HTTPException(422)
        if data.market_id is not None and session.get(Market, data.market_id) is None:
            raise HTTPException(422)
        values = data.model_dump(exclude={"expected_version"})
        values["market_name_other"] = (values["market_name_other"] or "").strip() or None
        values["notes"] = (values["notes"] or "").strip() or None
        if outcome is None:
            outcome = SaleOutcome(
                id=uuid4(),
                record_id=record.id,
                farmer_id=farmer_id,
                produce_batch_id=record.produce_batch_id,
                version=1,
                created_at=now,
                updated_at=now,
                **values,
            )
            session.add(outcome)
            kind, before = "outcome_recorded", None
        else:
            before = {key: _jsonable(getattr(outcome, key)) for key in values}
            for key, value in values.items():
                setattr(outcome, key, value)
            outcome.version += 1
            outcome.updated_at = now
            kind = "outcome_updated"
        add_event(
            session,
            record,
            kind,
            actor="farmer",
            details={
                "version": outcome.version,
                "after": {key: _jsonable(value) for key, value in values.items()},
                **({"before": before} if before else {}),
            },
            at=now,
        )
        session.commit()
        return record, outcome


def _jsonable(value):
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, datetime):
        return utc(value).isoformat()
    return value
