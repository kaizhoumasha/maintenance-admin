"""Authenticated local WMS controls. All callbacks pass through the WES HTTP receiver."""

from datetime import UTC, datetime
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, Request, Response
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, ConfigDict, Field

from app.core import get_settings, require_permission
from app.core.clock import unix_ms
from app.core.database import session_factory
from app.core.errors import AppError, ErrorCode
from app.core.identifiers import uuid7
from app.core.routing import new_router
from app.reliable.config import parse_reliable_config, targets_for_protocol
from app.services.opening_mock import mock_origin, task_wait_reason

router = new_router(
    prefix="/dev/opening-machine/wms/tasks",
    tags=["dev-opening-machine"],
    dependencies=[Depends(require_permission("dev:ecs:send_real"))],
)
Quantity = Annotated[int, Field(gt=0, le=2**63 - 1)]


class Quantities(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    upper_qty: Quantity
    lower_qty: Quantity


class SubmitTask(Quantities):
    task_id: str = Field(min_length=1, max_length=128, pattern=r"^[^/\x00]+$")
    dispatch_sequence: Quantity = 1
    workline_code: str | None = Field(default=None, min_length=1)
    product_code: str | None = Field(default=None, min_length=1)


class UpdateTask(Quantities):
    task_version: Quantity


async def _deliver(request: Request, action: str, task_id: str, **values):
    mock = request.app.state.opening_machine_wms_mock
    async with mock.lock:
        try:
            envelope, change = mock.prepare(
                action, task_id, str(uuid7()), unix_ms(datetime.now(UTC)), **values
            )
        except KeyError:
            raise AppError(ErrorCode.NOT_FOUND, "MOCK 工单不存在") from None
        except ValueError:
            raise AppError(ErrorCode.CONFLICT, "工单状态、版本或请求内容冲突") from None
        async with AsyncClient(
            transport=ASGITransport(app=request.app), base_url="http://localhost"
        ) as client:
            result = await client.post("/api/v1/wms/events", json=envelope)
        mock.finish_delivery(envelope, change, result.status_code)
        return Response(
            result.content, status_code=result.status_code, media_type="application/json"
        )


@router.post("")
async def submit(request: Request, body: SubmitTask):
    targets = parse_reliable_config(get_settings()).targets
    for protocol in ("wms-facts", "wms-decisions"):
        names = targets_for_protocol(targets, protocol)
        url = urlsplit(targets[names[0]].base_url or "") if len(names) == 1 else None
        if not url or url.scheme != "http" or url.hostname != "127.0.0.1":
            raise AppError(ErrorCode.CONFLICT, "请将 WMS 目标指向本地回环 MOCK")
    factory = getattr(request.app.state, "callback_session_factory", session_factory)
    async with factory() as session:
        if not await mock_origin(session):
            raise AppError(ErrorCode.CONFLICT, "请先配置独立的回环开箱机 MOCK 工作线")
    return await _deliver(request, "submit", **body.model_dump(exclude_none=True))


@router.get("/{task_id}")
async def status(request: Request, task_id: str):
    mock = request.app.state.opening_machine_wms_mock
    async with mock.lock:
        try:
            data = mock.task_status(task_id)
        except KeyError:
            raise AppError(ErrorCode.NOT_FOUND, "MOCK 工单不存在") from None

    factory = getattr(request.app.state, "callback_session_factory", session_factory)
    async with factory() as session:
        return {**data, "wes_wait_reason": await task_wait_reason(session, task_id)}


@router.put("/{task_id}/quantities")
async def update(request: Request, task_id: str, body: UpdateTask):
    return await _deliver(request, "update", task_id, **body.model_dump())


@router.post("/{task_id}/cancel")
async def cancel(request: Request, task_id: str):
    return await _deliver(request, "cancel", task_id)


@router.post("/{task_id}/complete")
async def complete(request: Request, task_id: str):
    return await _deliver(request, "complete", task_id)
