from typing import Annotated

from fastapi import Depends, Request

from app.businesses._components.sorting_task.ports import ForceCloseRequest
from app.core import SessionDep, require_permission
from app.core.errors import AppError, ErrorCode
from app.core.routing import new_router
from app.models import AuditLog
from app.schemas.sorting_task import SortingTaskForceCloseIn, SortingTaskForceCloseOut
from app.services.asset_audit import mutation

router = new_router(prefix="/sorting-tasks", tags=["sorting-tasks"])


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
