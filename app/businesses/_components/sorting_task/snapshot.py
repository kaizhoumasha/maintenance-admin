"""Read the bounded task summary shared by SMT runtime monitors."""

from sqlalchemy import case, select

from app.businesses._components.sorting_task.models import SortingTaskRecord
from app.core.errors import AppError, ErrorCode

MAX_OPEN_TASKS = 1001


def parse_sections(value: str | None, allowed: frozenset[str]) -> set[str] | None:
    if value is None:
        return None
    sections = {part.strip() for part in value.split(",") if part.strip()}
    if not sections or not sections <= allowed:
        raise AppError(ErrorCode.INVALID_REQUEST, "快照区域参数无效")
    return sections


def snapshot_revision(*values) -> str:
    return ":".join(str(value) for value in values)


async def read_open_task(
    session, workline_id: int, *, business_code: str, task_id: str | None = None
):
    open_filter = (
        SortingTaskRecord.work_line_id == workline_id,
        SortingTaskRecord.owner_domain == business_code,
        SortingTaskRecord.status.in_(("QUEUED", "PREPARING", "EXECUTING")),
    )
    open_tasks = (
        await session.execute(
            select(
                SortingTaskRecord.task_id,
                SortingTaskRecord.business_type,
                SortingTaskRecord.status,
                SortingTaskRecord.issued_timestamp,
                SortingTaskRecord.queue_revision,
                SortingTaskRecord.plan_revision,
            )
            .where(*open_filter)
            .order_by(
                case(
                    (SortingTaskRecord.status.in_(("PREPARING", "EXECUTING")), 0),
                    else_=1,
                ),
                SortingTaskRecord.issued_timestamp,
                SortingTaskRecord.dispatch_sequence,
                SortingTaskRecord.task_id,
            )
            .limit(MAX_OPEN_TASKS)
        )
    ).all()
    open_count = len(open_tasks)
    count_capped = open_count == MAX_OPEN_TASKS
    selected = next((row for row in open_tasks if row.task_id == task_id), None)
    if task_id is None:
        selected = open_tasks[0] if open_tasks else None
    else:
        selected = await session.scalar(
            select(SortingTaskRecord).where(
                SortingTaskRecord.task_id == task_id,
                SortingTaskRecord.work_line_id == workline_id,
                SortingTaskRecord.owner_domain == business_code,
            )
        )
        if selected is None:
            raise AppError(ErrorCode.NOT_FOUND, "SORTING-TASK 不存在")

    payload = None
    if selected:
        payload = {
            "task_id": selected.task_id,
            "business_type": selected.business_type,
            "status": selected.status,
            "issued_timestamp": selected.issued_timestamp,
            "plan_revision": selected.plan_revision,
            "closed_at_ms": getattr(selected, "closed_at_ms", None),
            "cancel_reason": getattr(selected, "cancel_reason", None),
            "other_open_count": max(
                0,
                open_count - (1 if selected.status in ("QUEUED", "PREPARING", "EXECUTING") else 0),
            ),
            "other_open_count_capped": count_capped,
        }
    revision = snapshot_revision(
        selected.task_id if selected else "none",
        selected.queue_revision if selected else 0,
        selected.plan_revision if selected else 0,
        selected.status if selected else "none",
        open_count,
        count_capped,
    )
    return (
        payload,
        selected.task_id if selected else None,
        bool(selected and selected.status in ("QUEUED", "PREPARING", "EXECUTING")),
        revision,
    )


async def read_recent_task(session, workline_id: int, *, business_code: str):
    task = await session.scalar(
        select(SortingTaskRecord)
        .where(
            SortingTaskRecord.work_line_id == workline_id,
            SortingTaskRecord.owner_domain == business_code,
            SortingTaskRecord.status.in_(("COMPLETED", "CANCELLED")),
        )
        .order_by(
            SortingTaskRecord.closed_at_ms.desc().nullslast(),
            SortingTaskRecord.task_id.desc(),
        )
        .limit(1)
    )
    if task is None:
        return None
    return {
        "task_id": task.task_id,
        "business_type": task.business_type,
        "status": task.status,
        "issued_timestamp": task.issued_timestamp,
        "closed_at_ms": task.closed_at_ms,
        "cancel_reason": task.cancel_reason,
    }


async def read_task_summary(
    session, workline_id: int, *, business_code: str, task_id: str | None = None
):
    task, task_id, task_open, task_revision = await read_open_task(
        session, workline_id, business_code=business_code, task_id=task_id
    )
    recent_task = await read_recent_task(session, workline_id, business_code=business_code)
    revision = snapshot_revision(
        task_revision,
        recent_task["task_id"] if recent_task else "none",
        recent_task["status"] if recent_task else "none",
        recent_task["closed_at_ms"] if recent_task else None,
    )
    return task, recent_task, task_id, task_open, revision
