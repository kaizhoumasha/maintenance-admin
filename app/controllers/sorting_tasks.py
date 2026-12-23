from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import BackgroundTasks, Depends, Path, Query, Request, Response
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.businesses._components.bin_roller.service import RackLockSetChanged
from app.businesses._components.sorting_task.ports import ForceCloseRequest
from app.core import SessionDep, error_responses, require_permission
from app.core.clock import unix_ms
from app.core.errors import AppError, ErrorCode
from app.core.request_context import get_trace_id
from app.core.routing import new_router
from app.database import SCHEMA
from app.models import AuditLog, User
from app.reliable.lifecycle import database_failure_code
from app.schemas.sorting_task import (
    SortingTaskForceCloseIn,
    SortingTaskForceCloseOut,
    SortingTaskForceNgAndResumeIn,
    SortingTaskForceNgAndResumeOut,
)
from app.schemas.sorting_task_monitoring import (
    SortingTaskHistoryPage,
    SortingTaskHistoryParams,
    SortingTaskMonitoringResponse,
)
from app.schemas.sorting_task_runtime import (
    SortingTaskInteractionDetail,
    SortingTaskInteractionPage,
    SortingTaskInteractionParams,
    SortingTaskInteractionSummary,
)
from app.services import audit_service, sorting_task_interactions
from app.services.asset_audit import mutation
from app.services.queries import sorting_task as sorting_task_query
from app.services.queries.common import readonly_session

router = new_router(prefix="/sorting-tasks", tags=["sorting-tasks"])


@router.get(
    "/{task_id}/monitoring",
    response_model=SortingTaskMonitoringResponse,
    responses=error_responses(404, 503),
)
async def get_sorting_task_monitoring(
    request: Request,
    task_id: Annotated[str, Path(min_length=1, max_length=100)],
    user: Annotated[User, Depends(require_permission("asset:workline:read"))],
):
    async with readonly_session(request) as session:
        return await sorting_task_query.read_monitoring(session, task_id)


@router.get(
    "/{task_id}/history",
    response_model=SortingTaskHistoryPage,
    responses=error_responses(400, 404, 503),
)
async def get_sorting_task_history(
    request: Request,
    task_id: Annotated[str, Path(min_length=1, max_length=100)],
    params: Annotated[SortingTaskHistoryParams, Query()],
    user: Annotated[User, Depends(require_permission("asset:workline:read"))],
):
    async with readonly_session(request) as session:
        result = await sorting_task_query.task_history(session, task_id, params)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务不存在")
    return result


@router.get(
    "/{task_id}/history",
    response_model=SortingTaskHistoryPage,
    responses=error_responses(400, 404, 503),
)
async def get_sorting_task_history(
    request: Request,
    task_id: Annotated[str, Path(min_length=1, max_length=100)],
    params: Annotated[SortingTaskHistoryParams, Query()],
    user: Annotated[User, Depends(require_permission("asset:workline:read"))],
):
    async with readonly_session(request) as session:
        result = await sorting_task_query.task_history(session, task_id, params)
    if result is None:
        raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务不存在")
    return result


@router.post(
    "/{task_id}/force-close",
    response_model=SortingTaskForceCloseOut,
)
async def force_close_task(
    task_id: str,
    body: SortingTaskForceCloseIn,
    request: Request,
    session: SessionDep,
    user: Annotated[object, Depends(require_permission("sorting:task:force_close"))],
) -> SortingTaskForceCloseOut:
    runtime = getattr(request.app.state, "business_runtime", None)
    if runtime is None:
        raise AppError(ErrorCode.INTERNAL_ERROR, "业务运行时不可用")
    for service in runtime.services.values():
        component = getattr(service, "components", {}).get("sorting_task")
        if component is None:
            continue
        async with mutation(session):
            owner = await component.read_task_owner(session, task_id=task_id)
            if owner is None:
                continue
            try:
                result = await component.force_close_task(
                    session,
                    ForceCloseRequest(
                        task_id=task_id,
                        reason=body.reason,
                        source=body.source,
                        operator=str(getattr(user, "id", "unknown")),
                        evidence=body.evidence,
                    ),
                )
            except ValueError as exc:
                raise AppError(ErrorCode.CONFLICT, str(exc)) from exc
            session.add(
                AuditLog(
                    user_id=getattr(user, "id", None),
                    action="sorting:task:force_close",
                    trace_id=getattr(request.state, "trace_id", "sorting-task-force-close"),
                    resource=f"sorting_task:{task_id}",
                    resource_id=None,
                    detail={
                        "task_id": task_id,
                        "reason": body.reason,
                        "source": body.source,
                        "evidence": body.evidence,
                    },
                )
            )
        return SortingTaskForceCloseOut(**result)
    raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务不存在")


@router.post(
    "/{task_id}/bins/{bin_work_id}/force-ng-and-resume",
    response_model=SortingTaskForceNgAndResumeOut,
    responses=error_responses(404, 409),
)
async def force_ng_and_resume(
    task_id: str,
    bin_work_id: int,
    body: SortingTaskForceNgAndResumeIn,
    request: Request,
    user: Annotated[User, Depends(require_permission("sorting:bin:force_ng_and_resume"))],
) -> SortingTaskForceNgAndResumeOut:
    runtime = getattr(request.app.state, "business_runtime", None)
    service = runtime.services.get("smt_auto") if runtime else None
    if service is None:
        raise AppError(ErrorCode.NOT_FOUND, "SMT-AUTO 业务运行时不可用")
    for attempt in range(3):
        try:
            async with service.capabilities.session_factory() as session, session.begin():
                if session.get_bind().dialect.name == "postgresql":
                    await session.connection(execution_options={"isolation_level": "SERIALIZABLE"})
                try:
                    result = await service.force_ng_and_resume(
                        session,
                        task_id=task_id,
                        bin_work_id=bin_work_id,
                        operator=user.id,
                        reason=body.reason,
                        now_ms=unix_ms(datetime.now(UTC)),
                    )
                except ValueError as exc:
                    raise AppError(ErrorCode.CONFLICT, str(exc)) from exc
                session.add(
                    AuditLog(
                        user_id=user.id,
                        action="sorting:bin:force_ng_and_resume",
                        trace_id=get_trace_id(),
                        resource="smt_auto_bin_work",
                        resource_id=bin_work_id,
                        detail={**result, "reason": body.reason, "bin_route": "NG"},
                    )
                )
                response = SortingTaskForceNgAndResumeOut(**result)
            request.state.audit_recorded = True
            return response
        except (RackLockSetChanged, DBAPIError) as exc:
            if isinstance(exc, DBAPIError) and database_failure_code(exc) != "40001":
                raise
            if attempt == 2:
                raise AppError(ErrorCode.CONFLICT, "工作线状态变化，请刷新重试") from exc


@asynccontextmanager
async def _runtime_reader(request):
    async with request.app.state.integration_history_session_factory() as session, session.begin():
        if session.get_bind().dialect.name == "postgresql":
            await session.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            )
        else:
            await session.connection(execution_options={"schema_translate_map": {SCHEMA: None}})
        yield session


read_runtime = require_permission("integration:history:read")
read_runtime_payload = require_permission("integration:payload:read")


@router.get(
    "/interactions",
    response_model=SortingTaskInteractionPage[SortingTaskInteractionSummary],
    responses=error_responses(400, 503),
)
async def list_sorting_task_interactions(
    request: Request,
    params: Annotated[SortingTaskInteractionParams, Query()],
    user: Annotated[User, Depends(read_runtime)],
):
    async with _runtime_reader(request) as session:
        return await sorting_task_interactions.list_interactions(session, params)


@router.get(
    "/interactions/{interaction_id}",
    response_model=SortingTaskInteractionDetail,
    responses=error_responses(404, 503),
)
async def get_sorting_task_interaction(
    request: Request,
    interaction_id: UUID,
    user: Annotated[User, Depends(read_runtime)],
):
    async with _runtime_reader(request) as session:
        return await sorting_task_interactions.get_interaction(session, interaction_id)


@router.get(
    "/interactions/{interaction_id}/steps/{step_id}/payload",
    response_class=Response,
    responses={
        **error_responses(404, 503),
        200: {
            "content": {
                "application/octet-stream": {"schema": {"type": "string", "format": "binary"}}
            }
        },
    },
)
async def get_sorting_task_interaction_payload(
    request: Request,
    interaction_id: UUID,
    step_id: UUID,
    background: BackgroundTasks,
    user: Annotated[User, Depends(read_runtime_payload)],
):
    async with _runtime_reader(request) as session:
        body, state, digest, size, peer = await sorting_task_interactions.read_step_payload(
            session, interaction_id, step_id
        )
        exchange_id, side = sorting_task_interactions.step_exchange_id(step_id)
    background.add_task(
        audit_service.record_payload_read,
        request.app.state.audit_session_factory,
        user_id=user.id,
        record_id=step_id,
        trace_id=get_trace_id(),
        ip=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        side=side,
        peer=peer,
        representation="wire",
        exchange_id=exchange_id,
    )
    return Response(
        body,
        media_type="application/octet-stream",
        headers={
            "X-Content-Type-Options": "nosniff",
            "X-Integration-Body-State": state,
            "X-Integration-Body-Sha256": digest,
            "X-Integration-Stored-Bytes": str(size),
        },
    )
