from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.sorting_task.snapshot import parse_sections, read_task_summary
from app.businesses.smt_auto import snapshot as auto_snapshot
from app.businesses.smt_manual import snapshot as manual_snapshot
from app.core.clock import unix_ms
from app.core.errors import AppError, ErrorCode
from app.models import WorkLine


async def read_sorting_task_snapshot(
    session: AsyncSession, workline_id: int, sections: str | None
) -> dict:
    line = await session.get(WorkLine, workline_id)
    if line is None or line.business_code not in ("smt_manual", "smt_auto"):
        raise AppError(ErrorCode.NOT_FOUND, "SMT 分拣工作线不存在")

    if line.business_code == "smt_manual":
        snapshot = await manual_snapshot.read_snapshot(
            session, line, manual_snapshot.parse_sections(sections)
        )
        return {**snapshot, "business_code": line.business_code}

    selected = parse_sections(
        sections, auto_snapshot.AUTO_SECTIONS | {"platform_scan", *auto_snapshot.ARM_SECTIONS}
    ) or set(auto_snapshot.AUTO_SECTIONS)
    snapshot = await auto_snapshot.read_snapshot(session, line, selected)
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
        ) = await read_task_summary(session, line.id, business_code=line.business_code)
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
