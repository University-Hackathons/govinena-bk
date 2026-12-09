from datetime import date
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Response
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth import UserDependency
from app.db.session import SessionDependency
from app.models import Market
from app.schemas.catalog import CatalogID
from app.schemas.decision_history import (
    Decision,
    EstimateResponse,
    HistoryEvent,
    HistoryPage,
    ModifiedRequest,
    OutcomeInput,
    OutcomeResponse,
    OutcomeStatus,
    RecordDetail,
    RecordSummary,
)
from app.schemas.produce import utc
from app.services.decision_history import (
    DISCLOSURE,
    DecisionHistory,
    outcome_values,
    parse_time,
    snapshot_hash,
)

router = APIRouter(prefix="/decision-history", tags=["decision history"])
NO_STORE = "private, no-store"


def decimal(value):
    return None if value is None else Decimal(str(value))


def summary_fields(service, record) -> dict:
    outcome = service.outcome_for(record)
    computed = outcome_values(record, outcome)
    recommended = record.snapshot.get("recommended", {})
    market_name = None
    if outcome is not None:
        market = service.session.get(Market, outcome.market_id) if outcome.market_id else None
        market_name = market.name if market else outcome.market_name_other
    return dict(
        id=record.id,
        produce_batch_id=record.produce_batch_id,
        source_type=record.source_type,
        agent_run_id=record.agent_run_id,
        revision_id=record.revision_id,
        monitor_id=record.monitor_id,
        crop_id=record.crop_id,
        crop_name=record.crop_name,
        quantity_kg=record.quantity_kg,
        decision=record.decision,
        decision_note=record.decision_note,
        decided_at=utc(record.decided_at) if record.decided_at else None,
        superseded_by_id=record.superseded_by_id,
        previous_record_id=record.previous_record_id,
        estimate=EstimateResponse(
            market_id=record.recommended_market_id,
            market_name=record.recommended_market_name,
            expected_net_proceeds_lkr=record.estimated_net_lkr,
            expected_gross_revenue_lkr=decimal(recommended.get("expected_gross_revenue_lkr")),
            total_cost_lkr=decimal(recommended.get("total_cost_lkr")),
            price_per_kg=decimal(recommended.get("price_per_kg")),
            assessed_at=utc(record.recommended_at),
        ),
        outcome=OutcomeResponse(
            **computed,
            version=outcome.version if outcome else None,
            sold_at=utc(outcome.sold_at) if outcome and outcome.sold_at else None,
            market_id=outcome.market_id if outcome else None,
            market_name=market_name,
            quantity_sold_kg=outcome.quantity_sold_kg if outcome else None,
            price_per_kg=outcome.price_per_kg if outcome else None,
            transport_cost_lkr=outcome.transport_cost_lkr if outcome else None,
            other_costs_lkr=outcome.other_costs_lkr if outcome else None,
            notes=outcome.notes if outcome else None,
            updated_at=utc(outcome.updated_at) if outcome else None,
        ),
        snapshot_verified=snapshot_hash(record.snapshot) == record.snapshot_sha256,
        captured_at=utc(record.captured_at),
    )


def detail(service, record) -> RecordDetail:
    return RecordDetail(
        **summary_fields(service, record),
        snapshot=record.snapshot,
        events=[
            HistoryEvent(
                id=event.id,
                kind=event.kind,
                actor=event.actor,
                details=event.details or {},
                created_at=utc(parse_time(event.created_at)),
            )
            for event in service.events(record)
        ],
        disclosure=DISCLOSURE,
    )


def storage(session, action):
    try:
        return action()
    except SQLAlchemyError:
        session.rollback()
        raise HTTPException(503) from None


@router.get("", response_model=HistoryPage)
def history(
    user: UserDependency,
    session: SessionDependency,
    response: Response,
    crop_id: CatalogID | None = None,
    market_id: CatalogID | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    decision: Decision | None = None,
    outcome_status: OutcomeStatus | None = None,
    page: Annotated[int, Query(ge=1, le=100000)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
):
    response.headers["Cache-Control"] = NO_STORE
    if date_from and date_to and date_from > date_to:
        raise HTTPException(422)
    service = DecisionHistory(session)

    def load():
        rows, total = service.page(
            user.id,
            crop_id=crop_id,
            market_id=market_id,
            date_from=date_from,
            date_to=date_to,
            decision=decision,
            outcome_status=outcome_status,
            page=page,
            page_size=page_size,
        )
        return HistoryPage(
            items=[RecordSummary(**summary_fields(service, row)) for row in rows],
            total=total,
            page=page,
            page_size=page_size,
            disclosure=DISCLOSURE,
        )

    return storage(session, load)


@router.get("/{id}", response_model=RecordDetail)
def record(id: UUID, user: UserDependency, session: SessionDependency, response: Response):
    response.headers["Cache-Control"] = NO_STORE
    service = DecisionHistory(session)
    return storage(session, lambda: detail(service, service.owned(user.id, id)))


@router.post("/{id}/decision", response_model=RecordDetail)
def modified(
    id: UUID,
    data: ModifiedRequest,
    user: UserDependency,
    session: SessionDependency,
    response: Response,
):
    response.headers["Cache-Control"] = NO_STORE
    service = DecisionHistory(session)
    return storage(session, lambda: detail(service, service.mark_modified(user.id, id, data.note)))


@router.put("/{id}/outcome", response_model=RecordDetail)
def outcome(
    id: UUID,
    data: OutcomeInput,
    user: UserDependency,
    session: SessionDependency,
    response: Response,
):
    response.headers["Cache-Control"] = NO_STORE
    service = DecisionHistory(session)
    return storage(session, lambda: detail(service, service.save_outcome(user.id, id, data)[0]))
