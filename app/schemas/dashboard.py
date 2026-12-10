from datetime import date, datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel


class CropQuantity(BaseModel):
    crop_id: str
    crop_name: str
    batches: int
    available_kg: Decimal
    reserved_kg: Decimal


class UpcomingBatch(BaseModel):
    id: UUID
    crop_name: str
    quantity_kg: Decimal
    status: Literal["available", "reserved"]
    sell_by: datetime
    past_sell_by: bool


class ProduceSummary(BaseModel):
    active_batches: int
    past_sell_by: int
    by_crop: list[CropQuantity]
    next_sell_by: list[UpcomingBatch]


class MonitorItem(BaseModel):
    id: UUID
    produce_batch_id: UUID
    crop_name: str
    status: Literal["active", "paused"]
    data_status: str
    market_name: str | None
    expected_net_proceeds_lkr: Decimal | None
    monitor_until: datetime
    last_checked_at: datetime | None
    has_pending_revision: bool


class MonitoringSummary(BaseModel):
    active: int
    items: list[MonitorItem]


class RecentRecommendation(BaseModel):
    id: UUID
    crop_name: str
    status: str
    approval: str
    market_name: str | None
    expected_net_proceeds_lkr: Decimal | None
    created_at: datetime


class RecommendationSummary(BaseModel):
    total: int
    accepted: int
    recent: list[RecentRecommendation]


class NotificationSummary(BaseModel):
    unread: int
    last_7_days: int


class OutcomeSummary(BaseModel):
    """Totals are null, not zero, when no reported outcome has enough data to calculate."""

    recorded: int
    complete: int
    incomplete: int
    with_calculated_net: int
    total_reported_net_lkr: Decimal | None
    average_difference_lkr: Decimal | None
    followed_recommendation: int
    with_market_reported: int


class TrendPoint(BaseModel):
    date: date
    median_price_per_kg: Decimal
    min_price_per_kg: Decimal
    max_price_per_kg: Decimal
    observations: int


class TrendSeries(BaseModel):
    crop_id: str
    crop_name: str
    markets: int
    observation_days: int
    points: list[TrendPoint]


class PriceTrends(BaseModel):
    """Only days with verified observations appear; days without data are omitted, not zero."""

    start_date: date
    end_date: date
    price_type: Literal["wholesale"]
    truncated: bool
    series: list[TrendSeries]


class DashboardSummary(BaseModel):
    as_of: datetime
    has_profile: bool
    produce: ProduceSummary
    monitoring: MonitoringSummary
    recommendations: RecommendationSummary
    notifications: NotificationSummary
    outcomes: OutcomeSummary
    price_trends: PriceTrends
