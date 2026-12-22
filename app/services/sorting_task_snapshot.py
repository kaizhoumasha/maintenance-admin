from datetime import UTC, datetime

from sqlalchemy import case, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.sorting_task.models import SortingTaskRecord
from app.businesses._components.sorting_task.snapshot import parse_sections, read_task_summary
from app.businesses.smt_auto import snapshot as auto_snapshot
from app.businesses.smt_manual import snapshot as manual_snapshot
from app.core.clock import unix_ms
from app.core.errors import AppError, ErrorCode
from app.models import WorkLine
from app.schemas.query import parse_filter
from app.services.filtering import FieldSpec, apply_filter
from app.services.pagination import paginate


async def list_sorting_tasks(session: AsyncSession, workline_id: int, params) -> dict:
    line = await session.get(WorkLine, workline_id)
    if line is None or line.business_code not in ("smt_manual", "smt_auto"):
        raise AppError(ErrorCode.NOT_FOUND, "SMT 分拣工作线不存在")
    open_statuses = ("QUEUED", "PREPARING", "EXECUTING")
    statement = (
        apply_filter(
            select(SortingTaskRecord),
            parse_filter(params.filter),
            {
                "task_id": FieldSpec(SortingTaskRecord.task_id, str, ("eq", "in", "ilike")),
                "business_type": FieldSpec(
                    SortingTaskRecord.business_type, str, ("eq", "in", "ilike")
                ),
                "status": FieldSpec(SortingTaskRecord.status, str, ("eq", "in")),
                "issued_timestamp": FieldSpec(
                    SortingTaskRecord.issued_timestamp, int, ("eq", "ge", "le", "between")
                ),
                "closed_at_ms": FieldSpec(
                    SortingTaskRecord.closed_at_ms,
                    int,
                    ("eq", "ge", "le", "between", "is_null", "not_null"),
                ),
                "plan_revision": FieldSpec(
                    SortingTaskRecord.plan_revision, int, ("eq", "ge", "le", "between")
                ),
            },
        )
        .where(
            SortingTaskRecord.work_line_id == workline_id,
            SortingTaskRecord.owner_domain == line.business_code,
        )
        .order_by(
            case((SortingTaskRecord.status.in_(open_statuses), 0), else_=1),
            SortingTaskRecord.issued_timestamp.desc(),
            SortingTaskRecord.dispatch_sequence.desc(),
            SortingTaskRecord.task_id.desc(),
        )
    )
    page = await paginate(session, statement, params)
    page["items"] = [
        {
            "task_id": task.task_id,
            "business_type": task.business_type,
            "status": task.status,
            "issued_timestamp": task.issued_timestamp,
            "closed_at_ms": task.closed_at_ms,
            "plan_revision": task.plan_revision,
            "progress": None,
        }
        for task in page["items"]
    ]
    _, _, current_task_id, _, _ = await read_task_summary(
        session, workline_id, business_code=line.business_code
    )
    return {**page, "current_task_id": current_task_id}


async def read_sorting_task_snapshot(
    session: AsyncSession, workline_id: int, sections: str | None, *, task_id: str | None = None
) -> dict:
    line = await session.get(WorkLine, workline_id)
    if line is None or line.business_code not in ("smt_manual", "smt_auto"):
        raise AppError(ErrorCode.NOT_FOUND, "SMT 分拣工作线不存在")

    if line.business_code == "smt_manual":
        snapshot = await manual_snapshot.read_snapshot(
            session, line, manual_snapshot.parse_sections(sections), task_id=task_id
        )
        return {**snapshot, "business_code": line.business_code}

    selected = parse_sections(
        sections, auto_snapshot.AUTO_SECTIONS | {"platform_scan", *auto_snapshot.ARM_SECTIONS}
    ) or set(auto_snapshot.AUTO_SECTIONS)
    snapshot = await auto_snapshot.read_snapshot(session, line, selected, task_id=task_id)
    has_pending_work = snapshot.pop("has_pending_work", False)
    task = recent_task = None
    task_open = False
    if "task" in selected:
        (
            task,
            recent_task,
            _,
            task_open,
            snapshot["snapshot_revision"]["task"],
        ) = await read_task_summary(
            session, line.id, business_code=line.business_code, task_id=task_id
        )
    outstanding = None
    if auto_snapshot.AUTO_SECTIONS <= selected:
        outstanding = not line.is_enabled and (task_open or has_pending_work)
    return {
        **snapshot,
        "observed_at_ms": unix_ms(datetime.now(UTC)),
        "work_line_id": line.id,
        "line_code": line.line_code,
        "line_name": line.line_name,
        "business_code": line.business_code,
        "is_enabled": line.is_enabled,
        "outstanding": outstanding,
        "task": task,
        "recent_task": recent_task,
    }
