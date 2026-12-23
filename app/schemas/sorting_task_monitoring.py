from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.monitoring import CompletenessOut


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
