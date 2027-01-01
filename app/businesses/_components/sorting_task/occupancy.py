"""Shared point occupancy projection for sorting rack lifecycles."""

from sqlalchemy import or_, select

from .material_models import SortingRack


def _point(location: str) -> dict:
    return {"kind": "RACK_POSITION", "location_code": location}


async def supersede_point_members(
    session,
    dispatch,
    *,
    work_line_id: int,
    point: str,
    current_job_id: str,
    current_action_id: str,
    now_ms: int,
    source_kinds: tuple[str, ...],
    rack_table=None,
) -> None:
    """Release arrived projections replaced by a newer rack at an exclusive point."""
    jobs = await dispatch.jobs(
        session,
        work_line_id=work_line_id,
        source_kinds=source_kinds,
        point=point,
        pending=True,
    )
    previous = {job.id for job in jobs if job.id != current_job_id}
    arrived_jobs = {
        job.id
        for job in jobs
        if job.id in previous
        and getattr(job, "actual_position", None)
        in (_point(point), {"type": "RACK_POSITION", "location_code": point})
    }
    if not previous:
        return
    if rack_table is None:
        rows = await session.scalars(
            select(SortingRack)
            .where(
                or_(SortingRack.rack_job_id.in_(previous), SortingRack.rack_work_id.in_(previous)),
                SortingRack.status.in_(("PLANNED", "PENDING", "STARTED", "ACTIVE")),
            )
            .with_for_update()
        )
        for row in rows:
            row_job_id = row.rack_job_id or row.rack_work_id
            if row_job_id not in arrived_jobs and row.arrived_at_ms is None:
                continue
            row.status = "SUPERSEDED"
            row.pending = False
            row.closed_at_ms = row.closed_at_ms or now_ms
            row.terminal_at_ms = row.terminal_at_ms or now_ms
            row.terminal_basis = _basis(row, point, current_job_id, current_action_id, now_ms)
        return
    rows = (
        await session.execute(
            select(rack_table)
            .where(
                or_(
                    rack_table.c.rack_job_id.in_(previous),
                    rack_table.c.rack_work_id.in_(previous),
                ),
                rack_table.c.status.in_(("PLANNED", "PENDING", "STARTED", "ACTIVE")),
            )
            .with_for_update()
        )
    ).mappings()
    for row in rows:
        row_job_id = row["rack_job_id"] or row["rack_work_id"]
        if row_job_id not in arrived_jobs and row["arrived_at_ms"] is None:
            continue
        await session.execute(
            rack_table.update()
            .where(rack_table.c.rack_assignment_id == row["rack_assignment_id"])
            .values(
                status="SUPERSEDED",
                pending=False,
                closed_at_ms=row["closed_at_ms"] or now_ms,
                terminal_at_ms=row["terminal_at_ms"] or now_ms,
                terminal_basis=_basis(row, point, current_job_id, current_action_id, now_ms),
            )
        )


def _basis(row, point, current_job_id, current_action_id, now_ms):
    existing = row.terminal_basis if hasattr(row, "terminal_basis") else row["terminal_basis"]
    return {
        **(existing or {}),
        "kind": "POINT_SUPERSEDED",
        "point": point,
        "superseded_by_rack_job_id": current_job_id,
        "superseded_by_action_id": current_action_id,
        "observed_at_ms": now_ms,
    }


__all__ = ["supersede_point_members"]
