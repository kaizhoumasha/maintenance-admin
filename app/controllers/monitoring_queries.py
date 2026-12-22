"""HTTP adapters for the four read-only monitoring query capabilities."""

from typing import Annotated

from fastapi import Depends, Path, Query, Request

from app.core import error_responses, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.routing import new_router
from app.models import User
from app.schemas.monitoring import MonitoringEnvelope, MonitoringParams
from app.services.queries import bin_roller, device_interaction, transport, wms_interaction
from app.services.queries.common import readonly_session

router = new_router(prefix="", tags=["monitoring-queries"])
read_history = require_permission("integration:history:read")


def _scope_context(params: MonitoringParams) -> None:
    if params.owner_domain is None or params.workline_id is None:
        raise AppError(ErrorCode.INVALID_REQUEST, "scope 查询必须提供 owner_domain 和 workline_id")


@router.get("/transports", response_model=MonitoringEnvelope, responses=error_responses(400, 503))
async def list_transports(
    request: Request,
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        return await transport.list_transports(session, params)


@router.get("/transports/{transport_task_id}", responses=error_responses(404, 503))
async def get_transport(
    request: Request,
    transport_task_id: Annotated[str, Path(min_length=1, max_length=256)],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        result = await transport.get_transport(session, transport_task_id)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "Transport 任务不存在")
    return result


@router.get(
    "/transports/{transport_task_id}/history",
    response_model=MonitoringEnvelope,
    responses=error_responses(400, 404, 503),
)
async def transport_history(
    request: Request,
    transport_task_id: Annotated[str, Path(min_length=1, max_length=256)],
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        result = await transport.history(session, transport_task_id, params)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "Transport 任务不存在")
    return result


@router.get(
    "/bin-roller/scopes", response_model=MonitoringEnvelope, responses=error_responses(400, 503)
)
async def list_bin_scopes(
    request: Request,
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        return await bin_roller.list_scopes(session, params)


@router.get("/bin-roller/scopes/{scope_id}", responses=error_responses(400, 404, 503))
async def get_bin_scope(
    request: Request,
    scope_id: Annotated[str, Path(min_length=1, max_length=256)],
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    _scope_context(params)
    async with readonly_session(request) as session:
        result = await bin_roller.get_scope(session, scope_id, params)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "BinRoller scope 不存在")
    return result


@router.get(
    "/bin-roller/scopes/{scope_id}/history",
    response_model=MonitoringEnvelope,
    responses=error_responses(400, 404, 503),
)
async def bin_scope_history(
    request: Request,
    scope_id: Annotated[str, Path(min_length=1, max_length=256)],
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    _scope_context(params)
    async with readonly_session(request) as session:
        if not await bin_roller.scope_exists(session, scope_id, params):
            raise AppError(ErrorCode.NOT_FOUND, "BinRoller scope 不存在")
        return await bin_roller.history(session, scope_id, params)


@router.get("/bin-roller/work-lines/{workline_id}/current", responses=error_responses(400, 503))
async def current_bin_workline(
    request: Request,
    workline_id: Annotated[int, Path(ge=1)],
    user: Annotated[User, Depends(read_history)],
    owner_domain: Annotated[str, Query(min_length=1, max_length=128)],
):
    async with readonly_session(request) as session:
        return await bin_roller.current_workline(session, workline_id, owner_domain)


@router.get(
    "/device-interactions", response_model=MonitoringEnvelope, responses=error_responses(400, 503)
)
async def list_device_interactions(
    request: Request,
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        return await device_interaction.list_interactions(session, params)


@router.get("/device-interactions/{interaction_id}", responses=error_responses(404, 503))
async def get_device_interaction(
    request: Request,
    interaction_id: Annotated[str, Path(min_length=3, max_length=768)],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        result = await device_interaction.get_interaction(session, interaction_id)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "设备交互事实不存在")
    return result


@router.get(
    "/devices/{device_code}/interactions",
    response_model=MonitoringEnvelope,
    responses=error_responses(400, 503),
)
async def list_device_code_interactions(
    request: Request,
    device_code: Annotated[str, Path(min_length=1, max_length=128)],
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        return await device_interaction.list_device_interactions(session, device_code, params)


@router.get(
    "/wms-interactions", response_model=MonitoringEnvelope, responses=error_responses(400, 503)
)
async def list_wms_interactions(
    request: Request,
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        return await wms_interaction.list_interactions(session, params)


@router.get("/wms-interactions/{interaction_id}", responses=error_responses(404, 503))
async def get_wms_interaction(
    request: Request,
    interaction_id: Annotated[str, Path(min_length=3, max_length=768)],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        result = await wms_interaction.get_interaction(session, interaction_id)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "WMS 交互事实不存在")
    return result


@router.get(
    "/wms/operations/{operation_id}/history",
    response_model=MonitoringEnvelope,
    responses=error_responses(400, 503),
)
async def wms_operation_history(
    request: Request,
    operation_id: Annotated[str, Path(min_length=1, max_length=256)],
    params: Annotated[MonitoringParams, Query()],
    user: Annotated[User, Depends(read_history)],
):
    async with readonly_session(request) as session:
        return await wms_interaction.operation_history(session, operation_id, params)
