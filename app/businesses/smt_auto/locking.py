"""One ordered AUTO admission lock set; a changed set requires a fresh transaction."""

from time import perf_counter

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.businesses._components.bin_roller.service import RackLockSetChanged
from app.models import Device, WorkLine
from app.reliable.lifecycle import database_failure_code
from app.services.device_bindings import resolve_binding

from .models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoInboundSourceMember,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoSupplyMember,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)


class WorkLineBusy(RuntimeError):
    def __init__(self, work_line_id):
        self.work_line_id = work_line_id
        super().__init__(f"work line {work_line_id} is busy")


async def lock_workline(session, work_line_id, *, nowait=False):
    try:
        return await session.scalar(
            select(WorkLine.id).where(WorkLine.id == work_line_id).with_for_update(nowait=nowait)
        )
    except DBAPIError as error:
        if nowait and database_failure_code(error) == "55P03":
            raise WorkLineBusy(work_line_id) from error
        raise


async def lock_line(
    session,
    dispatch,
    work_line_id,
    *,
    include_job_ids=(),
    roller=None,
    timing=None,
    task_id=None,
    nowait=False,
):
    started = perf_counter() if timing is not None else 0.0
    try:
        await lock_workline(session, work_line_id, nowait=nowait)
    finally:
        if timing is not None:
            timing["workline_lock_ms"] += (perf_counter() - started) * 1000
    if dispatch is None:
        if timing is not None:
            timing["all_locks_ms"] += (perf_counter() - started) * 1000
        return {}
    devices = tuple(
        await session.scalars(
            select(Device)
            .where(Device.work_line_id == work_line_id)
            .order_by(Device.id)
            .with_for_update()
        )
    )
    bindings = {
        device.device_code: await resolve_binding(session, device.device_code) for device in devices
    }
    jobs = await dispatch.admission_jobs(
        session, work_line_id=work_line_id, include_late_arrivals=roller is not None
    )
    original = tuple(sorted(job.id for job in jobs))
    job_ids = tuple(sorted(set(original) | set(include_job_ids)))
    await dispatch.lock_admission_jobs(session, job_ids=job_ids)
    current = await dispatch.admission_jobs(
        session, work_line_id=work_line_id, include_late_arrivals=roller is not None
    )
    if tuple(sorted(job.id for job in current)) != original:
        raise RackLockSetChanged("original AUTO dispatch jobs changed during lock acquisition")
    task_scope = select(AutoTask.task_id).where(AutoTask.work_line_id == work_line_id)
    if task_id is not None:
        task_scope = task_scope.where(AutoTask.task_id == task_id)
    tasks = tuple(await session.scalars(task_scope.order_by(AutoTask.task_id).with_for_update()))
    for model in (
        AutoTaskInput,
        AutoSupplyMember,
        AutoInboundSourceMember,
        AutoOutboundSourceMember,
        AutoBinWork,
        AutoInboundPlate,
        AutoOutboundPlate,
        AutoInboundDecisionRound,
        AutoOutboundDecisionRound,
        AutoTaskRequest,
    ):
        condition = model.task_id.in_(tasks)
        if model is AutoBinWork:
            condition = model.work_line_id == work_line_id
            if task_id is not None:
                condition &= model.task_id.in_(tasks)
        await session.execute(
            select(model.id).where(condition).order_by(model.id).with_for_update()
        )
    if roller is not None:
        await roller.lock_production_subjects(session, work_line_id, jobs)
    await dispatch.lock_admission_actions(session, job_ids=job_ids)
    current = await dispatch.admission_jobs(
        session, work_line_id=work_line_id, include_late_arrivals=roller is not None
    )
    if tuple(sorted(job.id for job in current)) != original:
        raise RackLockSetChanged("original AUTO dispatch jobs changed during lock acquisition")
    if timing is not None:
        timing["all_locks_ms"] += (perf_counter() - started) * 1000
    return bindings
