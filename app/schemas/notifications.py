from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

Category = Literal[
    "recommendation_created",
    "better_market",
    "deadline_approaching",
    "monitoring_completed",
    "data_unavailable",
]


class NotificationResponse(BaseModel):
    id: UUID
    category: Category
    severity: Literal["info", "success", "warning", "critical"]
    title: str
    message: str
    entity_type: Literal["agent_run", "monitor", "produce_batch"]
    entity_id: UUID
    produce_batch_id: UUID | None
    link: str
    created_at: datetime
    read_at: datetime | None
    read: bool


class NotificationPage(BaseModel):
    items: list[NotificationResponse]
    total: int
    unread_count: int
    page: int
    page_size: int


class UnreadCount(BaseModel):
    unread_count: int


class MarkAllResponse(BaseModel):
    updated: int
    unread_count: int


class PreferencesBase(BaseModel):
    model_config = ConfigDict(extra="forbid")
    recommendation_created: bool
    better_market: bool
    deadline_approaching: bool
    monitoring_completed: bool
    data_unavailable: bool
    deadline_lead_hours: int = Field(ge=1, le=168)
    external_enabled: bool


class PreferencesUpdate(PreferencesBase):
    pass


class PreferencesResponse(PreferencesBase):
    available_external_channels: list[str]
    updated_at: datetime | None
