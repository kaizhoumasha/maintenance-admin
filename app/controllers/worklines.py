from typing import Annotated

from fastapi import Depends, Query, Request
from sqlalchemy import case, select

from app.businesses import catalog
from app.businesses._components.sorting_task.models import SortingTaskRecord
from app.controllers.asset_dependencies import actor
from app.core import SessionDep, error_responses, require_permission
from app.core.deps import require_admin
from app.core.errors import AppError, ErrorCode
from app.core.routing import new_router
from app.schemas.base import DatabaseId, Page
from app.schemas.query import UserListParams, parse_filter
from app.schemas.sorting_task_monitoring import (
    SortingTaskListPage,
    SortingTaskListParams,
    SortingTaskMonitoringResponse,
)
from app.schemas.workline import WorkLineCreate, WorkLineRead, WorkLineUpdate
from app.services import workline_service as service
from app.services.queries import sorting_task as sorting_task_query
from app.services.queries.common import readonly_session

router = new_router(
    prefix="/work-lines", tags=["work-lines"], dependencies=[Depends(require_admin)]
)


@router.get(
    "",
    response_model=Page[WorkLineRead],
    dependencies=[Depends(require_permission("asset:workline:read"))],
)
async def list_worklines(session: SessionDep, params: Annotated[UserListParams, Query()]):
    return await service.list_worklines(session, params, parse_filter(params.filter))


@router.post(
    "",
    status_code=201,
    response_model=WorkLineRead,
    responses=error_responses(409),
    dependencies=[Depends(require_permission("asset:workline:create"))],
)
async def create_workline(request: Request, data: WorkLineCreate, session: SessionDep):
    result = await service.create_workline(
        session, data, actor=actor(request), definition_lookup=catalog.get_definition
    )
    request.state.audit_recorded = True
    return result


@router.get(
    "/{workline_id}",
    response_model=WorkLineRead,
    responses=error_responses(404),
    dependencies=[Depends(require_permission("asset:workline:read"))],
)
async def get_workline(workline_id: DatabaseId, session: SessionDep):
    return await service.read_workline(session, workline_id)


@router.get(
    "/{workline_id}/sorting-tasks",
    response_model=SortingTaskListPage,
    responses=error_responses(400, 404, 503),
    dependencies=[Depends(require_permission("asset:workline:read"))],
)
async def list_workline_sorting_tasks(
    request: Request,
    workline_id: DatabaseId,
    params: Annotated[SortingTaskListParams, Query()],
):
    async with readonly_session(request) as session:
        return await sorting_task_query.list_tasks(session, workline_id, params)


@router.get(
    "/{workline_id}/sorting-task/monitoring",
    response_model=SortingTaskMonitoringResponse,
    responses=error_responses(404, 503),
    dependencies=[Depends(require_permission("asset:workline:read"))],
)
async def get_sorting_task_monitoring(
    request: Request,
    workline_id: DatabaseId,
    task_id: Annotated[str | None, Query(min_length=1, max_length=100)] = None,
):
    async with readonly_session(request) as session:
        if task_id is None:
            task_id = await session.scalar(
                select(SortingTaskRecord.task_id)
                .where(
                    SortingTaskRecord.work_line_id == workline_id,
                    SortingTaskRecord.status.in_(("QUEUED", "PREPARING", "EXECUTING")),
                )
                .order_by(
                    case(
                        (SortingTaskRecord.status.in_(("PREPARING", "EXECUTING")), 0),
                        else_=1,
                    ),
                    SortingTaskRecord.issued_timestamp.desc(),
                    SortingTaskRecord.dispatch_sequence.desc(),
                    SortingTaskRecord.task_id.desc(),
                )
                .limit(1)
            )
            if task_id is None:
                raise AppError(ErrorCode.NOT_FOUND, "SORTING 任务不存在")
        return await sorting_task_query.read_monitoring(session, task_id, workline_id=workline_id)


@router.put(
    "/{workline_id}",
    response_model=WorkLineRead,
    responses=error_responses(404, 409),
    dependencies=[Depends(require_permission("asset:workline:update"))],
)
async def update_workline(
    request: Request, workline_id: DatabaseId, data: WorkLineUpdate, session: SessionDep
):
    result = await service.update_workline(
        session, workline_id, data, actor=actor(request), definition_lookup=catalog.get_definition
    )
    request.state.audit_recorded = True
    return result


@router.delete(
    "/{workline_id}",
    status_code=204,
    responses=error_responses(404, 409),
    dependencies=[Depends(require_permission("asset:workline:delete"))],
)
async def delete_workline(
    request: Request,
    workline_id: DatabaseId,
    session: SessionDep,
    version: Annotated[int, Query(ge=1)],
):
    await service.delete_workline(session, workline_id, version=version, actor=actor(request))
    request.state.audit_recorded = True
