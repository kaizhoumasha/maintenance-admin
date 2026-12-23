from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.base import PageParams
from app.schemas.monitoring import CompletenessOut, MonitoringParams, PageOut


class SortingTaskListParams(PageParams):
    status: Literal["PREPARING", "EXECUTING", "QUEUED", "COMPLETED", "CANCELLED"] | None = None


class SortingTaskListItem(BaseModel):
    task_id: str
    business_type: Literal["inbound", "outbound"]
    status: Literal["PREPARING", "EXECUTING", "QUEUED", "COMPLETED", "CANCELLED"]
    issued_timestamp: int
    closed_at_ms: int | None
    plan_revision: int
    work_line_id: int


class SortingTaskListPage(BaseModel):
    items: list[SortingTaskListItem]
    total: int
    start: int
    end: int


class SortingTaskHistoryParams(MonitoringParams):
    limit: int = Field(50, ge=1, le=200)


class SortingTaskHistoryItem(BaseModel):
    evidence_id: str
    event_type: str
    occurred_at: datetime
    recorded_at: datetime | None = None
    time_basis: str
    fact_type: str
    source: dict[str, Any]
    task_id: str
    state: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)


class SortingTaskHistoryPage(BaseModel):
    items: list[SortingTaskHistoryItem]
    summary: dict[str, Any] = Field(default_factory=dict)
    page: PageOut = Field(default_factory=PageOut)
    observed_at: datetime
    completeness: CompletenessOut


class SortingTaskMonitoringTask(BaseModel):
    task_id: str
    task_type: Literal["SORTING"]
    business_code: Literal["smt_manual", "smt_auto"]
    status: Literal["PREPARING", "EXECUTING", "QUEUED", "COMPLETED", "CANCELLED"]
    workline_id: int
    queue_revision: int
    plan_revision: int
    revision: dict[str, int]


class SortingTaskBusinessState(BaseModel):
    stage: str
    stage_basis: list[str] = Field(default_factory=list)
    anomalies: list[str] = Field(default_factory=list)


class SortingTaskDomainStats(BaseModel):
    related_count: int
    open_count: int
    anomaly_count: int
    detail_available: bool
    completeness: CompletenessOut


class SortingTaskMonitoringDetail(BaseModel):
    history_endpoint: str | None = None
    domains: list[Literal["transport", "bin_roller", "device", "wms"]]
    query_links: dict[str, list[str]] = Field(default_factory=dict)


class SortingTaskMonitoringResponse(BaseModel):
    task: SortingTaskMonitoringTask
    business: SortingTaskBusinessState
    domain_stats: dict[str, SortingTaskDomainStats]
    detail: SortingTaskMonitoringDetail
    observed_at: datetime
    completeness: CompletenessOut
