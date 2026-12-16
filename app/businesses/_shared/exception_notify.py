"""Shared exception-notification payload and its single formal command declaration."""

from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.integrations.ecs_command import ecs_command
from app.integrations.ecs_command.contracts import ErrorDetail, Millis, Text


class ExceptionDecision(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    operation: Text
    operation_id: Text
    response_timestamp: Millis
    result: Literal["REJECT", "NG"]
    business_exception_code: Text
    detail_message: Text


class ExceptionNotifyResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    resolution: Literal["CLEARED"]
    operator_note: Text


@ecs_command(
    "EXCEPTION_NOTIFY",
    any_device_role=True,
    annex_id="ecs.exception_notify",
    annex_version="1",
    result=ExceptionNotifyResult,
    error=ErrorDetail,
    timeout_min_ms=0,
    timeout_max_ms=0,
)
class ExceptionNotify(BaseModel):
    """Alarm evidence carried inside the normal ECS command envelope."""

    model_config = ConfigDict(strict=True, extra="ignore")

    exception_code: Text
    action_required: Literal["RESCAN_OR_MANUAL_CHECK", "MANUAL_CHECK"]
    source_command_code: Text | None = None
    wms_decision: ExceptionDecision | None = None
