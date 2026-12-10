"""Per-farmer dashboard aggregates.

Every figure comes from stored records owned by the farmer, or from verified imported price
observations. Missing data is reported as missing (null values and explicit counts), never
filled with zeros or illustrative values.
"""

from collections import defaultdict
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from statistics import median

from sqlalchemy import case, func, select

from app.models import (
    AgentRun,
    Crop,
    DecisionRecord,
    FarmerProfile,
    MarketPriceObservation,
    MonitoredRecommendation,
    Notification,
    ProduceBatch,
    RecommendationRevision,
    SaleOutcome,
)
from app.schemas.prices import SL
from app.schemas.produce import utc
from app.services.decision_history import outcome_values
from app.services.net_return import money

ACTIVE_BATCH = ("available", "reserved")
ACTIVE_MONITOR = ("active", "paused")
TREND_DAYS = 30
TREND_CROPS = 4
TREND_ROW_LIMIT = 5000
RECENT = 5


def _decimal(value):
    return None if value is None else Decimal(str(value))


class Dashboard:
    def __init__(self, session):
        self.session = session

    def summary(self, farmer_id, now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        has_profile = self.session.get(FarmerProfile, farmer_id) is not None
        produce = self.produce(farmer_id, now)
        recommendations = self.recommendations(farmer_id)
        return {
            "as_of": now,
            "has_profile": has_profile,
            "produce": produce,
            "monitoring": self.monitoring(farmer_id),
            "recommendations": recommendations,
            "notifications": self.notifications(farmer_id, now),
            "outcomes": self.outcomes(farmer_id),
            "price_trends": self.price_trends([row["crop_id"] for row in produce["by_crop"]], now),
        }

    def produce(self, farmer_id, now) -> dict:
        active = (ProduceBatch.farmer_id == farmer_id) & ProduceBatch.status.in_(ACTIVE_BATCH)
        grouped = self.session.execute(
            select(
                ProduceBatch.crop_id,
                Crop.name_en,
                func.count(),
                func.sum(
                    case((ProduceBatch.status == "available", ProduceBatch.quantity_kg), else_=0)
                ),
                func.sum(
                    case((ProduceBatch.status == "reserved", ProduceBatch.quantity_kg), else_=0)
                ),
                func.sum(case((ProduceBatch.sell_by < now, 1), else_=0)),
            )
            .join(Crop, Crop.id == ProduceBatch.crop_id)
            .where(active)
            .group_by(ProduceBatch.crop_id, Crop.name_en)
            .order_by(func.sum(ProduceBatch.quantity_kg).desc(), ProduceBatch.crop_id)
        ).all()
        upcoming = self.session.execute(
            select(ProduceBatch, Crop.name_en)
            .join(Crop, Crop.id == ProduceBatch.crop_id)
            .where(active)
            .order_by(ProduceBatch.sell_by, ProduceBatch.id)
            .limit(RECENT)
        ).all()
        return {
            "active_batches": sum(row[2] for row in grouped),
            "past_sell_by": sum(int(row[5] or 0) for row in grouped),
            "by_crop": [
                {
                    "crop_id": crop_id,
                    "crop_name": name,
                    "batches": count,
                    "available_kg": _decimal(available or 0),
                    "reserved_kg": _decimal(reserved or 0),
                }
                for crop_id, name, count, available, reserved, _ in grouped
            ],
            "next_sell_by": [
                {
                    "id": batch.id,
                    "crop_name": name,
                    "quantity_kg": batch.quantity_kg,
                    "status": batch.status,
                    "sell_by": utc(batch.sell_by),
                    "past_sell_by": utc(batch.sell_by) < now,
                }
                for batch, name in upcoming
            ],
        }

    def monitoring(self, farmer_id) -> dict:
        owned = (
            MonitoredRecommendation.farmer_id == farmer_id
        ) & MonitoredRecommendation.status.in_(ACTIVE_MONITOR)
        active = self.session.scalar(
            select(func.count()).select_from(MonitoredRecommendation).where(owned)
        )
        pending = (
            select(RecommendationRevision.id)
            .where(
                RecommendationRevision.monitor_id == MonitoredRecommendation.id,
                RecommendationRevision.status == "proposed",
            )
            .exists()
        )
        rows = self.session.execute(
            select(MonitoredRecommendation, Crop.name_en, pending)
            .join(ProduceBatch, ProduceBatch.id == MonitoredRecommendation.produce_batch_id)
            .join(Crop, Crop.id == ProduceBatch.crop_id)
            .where(owned)
            .order_by(MonitoredRecommendation.monitor_until, MonitoredRecommendation.id)
            .limit(RECENT)
        ).all()
        return {
            "active": active,
            "items": [
                {
                    "id": monitor.id,
                    "produce_batch_id": monitor.produce_batch_id,
                    "crop_name": crop,
                    "status": monitor.status,
                    "data_status": monitor.data_status,
                    "market_name": (monitor.current_recommendation or {}).get("market_name"),
                    "expected_net_proceeds_lkr": _decimal(
                        (monitor.current_recommendation or {}).get("expected_net_proceeds_lkr")
                    ),
                    "monitor_until": utc(monitor.monitor_until),
                    "last_checked_at": utc(monitor.last_checked_at)
                    if monitor.last_checked_at
                    else None,
                    "has_pending_revision": bool(has_pending),
                }
                for monitor, crop, has_pending in rows
            ],
        }

    def recommendations(self, farmer_id) -> dict:
        owned = (AgentRun.farmer_id == farmer_id) & (AgentRun.origin == "farmer")
        total, accepted = self.session.execute(
            select(
                func.count(), func.sum(case((AgentRun.approval == "accepted", 1), else_=0))
            ).where(owned)
        ).one()
        rows = self.session.execute(
            select(AgentRun, Crop.name_en)
            .join(ProduceBatch, ProduceBatch.id == AgentRun.produce_batch_id)
            .join(Crop, Crop.id == ProduceBatch.crop_id)
            .where(owned)
            .order_by(AgentRun.created_at.desc(), AgentRun.id)
            .limit(RECENT)
        ).all()
        recent = []
        for run, crop in rows:
            recommendation = (run.state or {}).get("recommendation") or {}
            recent.append(
                {
                    "id": run.id,
                    "crop_name": crop,
                    "status": run.status,
                    "approval": run.approval,
                    "market_name": recommendation.get("market_name"),
                    "expected_net_proceeds_lkr": _decimal(
                        recommendation.get("expected_net_proceeds_lkr")
                    ),
                    "created_at": utc(run.created_at),
                }
            )
        return {"total": total, "accepted": int(accepted or 0), "recent": recent}

    def notifications(self, farmer_id, now) -> dict:
        unread, recent = self.session.execute(
            select(
                func.sum(case((Notification.read_at.is_(None), 1), else_=0)),
                func.sum(case((Notification.created_at >= now - timedelta(days=7), 1), else_=0)),
            ).where(Notification.user_id == farmer_id)
        ).one()
        return {"unread": int(unread or 0), "last_7_days": int(recent or 0)}

    def outcomes(self, farmer_id) -> dict:
        rows = self.session.execute(
            select(DecisionRecord, SaleOutcome)
            .join(SaleOutcome, SaleOutcome.record_id == DecisionRecord.id)
            .where(DecisionRecord.farmer_id == farmer_id)
        ).all()
        values = [outcome_values(record, outcome) for record, outcome in rows]
        calculated = [value for value in values if value["actual_net_lkr"] is not None]
        followed = [v for v in values if v["followed_recommendation"] is not None]
        differences = [value["difference_lkr"] for value in calculated]
        return {
            "recorded": len(values),
            "complete": sum(value["status"] == "complete" for value in values),
            "incomplete": sum(value["status"] == "incomplete" for value in values),
            "with_calculated_net": len(calculated),
            "total_reported_net_lkr": money(
                sum((v["actual_net_lkr"] for v in calculated), Decimal(0))
            )
            if calculated
            else None,
            "average_difference_lkr": money(sum(differences, Decimal(0)) / len(differences))
            if differences
            else None,
            "followed_recommendation": sum(bool(v["followed_recommendation"]) for v in followed),
            "with_market_reported": len(followed),
        }

    def price_trends(self, crop_ids, now) -> dict:
        crop_ids = crop_ids[:TREND_CROPS]
        end_day = now.astimezone(SL).date()
        start_day = end_day - timedelta(days=TREND_DAYS - 1)
        start = datetime.combine(start_day, time(), SL).astimezone(UTC)
        result = {
            "start_date": start_day,
            "end_date": end_day,
            "price_type": "wholesale",
            "truncated": False,
            "series": [],
        }
        if not crop_ids:
            return result
        names = dict(
            self.session.execute(select(Crop.id, Crop.name_en).where(Crop.id.in_(crop_ids))).all()
        )
        rows = self.session.execute(
            select(
                MarketPriceObservation.crop_id,
                MarketPriceObservation.market_id,
                MarketPriceObservation.observed_at,
                MarketPriceObservation.price_per_kg,
            )
            .where(
                MarketPriceObservation.crop_id.in_(crop_ids),
                MarketPriceObservation.price_type == "wholesale",
                MarketPriceObservation.price_per_kg.is_not(None),
                MarketPriceObservation.observed_at >= start,
                MarketPriceObservation.observed_at <= now,
            )
            .order_by(MarketPriceObservation.observed_at)
            .limit(TREND_ROW_LIMIT + 1)
        ).all()
        result["truncated"] = len(rows) > TREND_ROW_LIMIT
        days = defaultdict(lambda: defaultdict(list))
        markets = defaultdict(set)
        for crop_id, market_id, observed_at, price in rows[:TREND_ROW_LIMIT]:
            days[crop_id][utc(observed_at).astimezone(SL).date()].append(Decimal(price))
            markets[crop_id].add(market_id)
        for crop_id in crop_ids:
            points = [
                {
                    "date": day,
                    "median_price_per_kg": money(median(prices)),
                    "min_price_per_kg": money(min(prices)),
                    "max_price_per_kg": money(max(prices)),
                    "observations": len(prices),
                }
                for day, prices in sorted(days[crop_id].items())
            ]
            result["series"].append(
                {
                    "crop_id": crop_id,
                    "crop_name": names.get(crop_id, crop_id),
                    "markets": len(markets[crop_id]),
                    "observation_days": len(points),
                    "points": points,
                }
            )
        return result
