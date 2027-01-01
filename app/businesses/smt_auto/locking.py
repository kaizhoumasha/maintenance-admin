"""One ordered AUTO admission lock set; a changed set requires a fresh transaction."""

from time import perf_counter

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError

from app.businesses._components.bin_roller.service import RackLockSetChanged
from app.businesses._components.sorting_task.material_models import (
    SortingDecisionRound,
    SortingMaterial,
    SortingRack,
)
from app.models import Device, WorkLine
from app.reliable.lifecycle import database_failure_code
from app.services.device_bindings import resolve_binding

from .models import (
    AutoBinWork,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)


class WorkLineBusy(RuntimeError):
    def __init__(self, work_line_id):
        self.work_line_id = work_line_id
        super().__init__(f"work line {work_line_id} is busy")


async def lock_workline(session, work_line_id, *, nowait=False):
    started = perf_counter()
    try:
        line = await session.scalar(
            select(WorkLine.id).where(WorkLine.id == work_line_id).with_for_update(nowait=nowait)
        )
    except DBAPIError as error:
        if nowait and database_failure_code(error) == "55P03":
            raise WorkLineBusy(work_line_id) from error
        raise
    timing = getattr(session, "info", {}).get("auto_lock_timing")
    if line is not None and timing is not None and "acquired" not in timing:
        acquired = perf_counter()
        timing.update(
            work_line_id=work_line_id,
            acquired=acquired,
            workline_lock_wait_ms=(acquired - started) * 1000,
        )
    return line


async def lock_line(session, dispatch, work_line_id, *, nowait=False, **scope):
    try:
        return await _lock_line(session, dispatch, work_line_id, nowait=nowait, **scope)
    except DBAPIError as error:
        if nowait and database_failure_code(error) == "55P03":
            raise WorkLineBusy(work_line_id) from error
        raise


async def _lock_line(
    session,
    dispatch,
    work_line_id,
    *,
    include_job_ids=(),
    roller=None,
    timing=None,
    task_id=None,
    material_id=None,
    nowait=False,
):
    # Only the caller-owned SERIALIZABLE TASK attempt can reuse a full admission.
    # Savepoint rollback can release locks, so never publish or reuse inside one.
    cache = getattr(session, "info", {}).get("auto_task_locks")
    scope = None
    if (
        cache is not None
        and dispatch is not None
        and material_id is None
        and not session.in_nested_transaction()
    ):
        include_job_ids = tuple(include_job_ids)
        scope = (session.get_transaction(), dispatch, work_line_id, task_id)
        held = cache.get(scope)
        if held is not None:
            prior_roller, covered, bindings = held
            if (roller is None or roller is prior_roller) and covered.issuperset(include_job_ids):
                # Own writes can admit another job even under a stable snapshot.
                current = await dispatch.admission_jobs(
                    session,
                    work_line_id=work_line_id,
                    include_late_arrivals=roller is not None,
                    task_id=task_id,
                )
                if all(job.id in covered for job in current):
                    return bindings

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
            .with_for_update(nowait=nowait)
        )
    )
    bindings = {
        device.device_code: await resolve_binding(session, device.device_code) for device in devices
    }
    jobs = await dispatch.admission_jobs(
        session,
        work_line_id=work_line_id,
        include_late_arrivals=roller is not None,
        task_id=task_id,
    )
    original = tuple(sorted(job.id for job in jobs))
    job_ids = tuple(sorted(set(original) | set(include_job_ids)))
    await dispatch.lock_admission_jobs(session, job_ids=job_ids, nowait=nowait)
    current = await dispatch.admission_jobs(
        session,
        work_line_id=work_line_id,
        include_late_arrivals=roller is not None,
        task_id=task_id,
    )
    if tuple(sorted(job.id for job in current)) != original:
        raise RackLockSetChanged("original AUTO dispatch jobs changed during lock acquisition")
    if task_id is None and roller is not None:
        # A line-scoped roller checkpoint owns no task. Only unbound arrivals
        # can belong to this scope; do not admit unrelated business history.
        tasks = ()
        models = (AutoBinWork,)
    else:
        task_scope = select(AutoTask.task_id).where(AutoTask.work_line_id == work_line_id)
        if task_id is not None:
            task_scope = task_scope.where(AutoTask.task_id == task_id)
        if material_id is None:
            task_scope = task_scope.with_for_update(nowait=nowait)
        tasks = tuple(await session.scalars(task_scope.order_by(AutoTask.task_id)))
        models = (
            AutoTaskInput,
            SortingRack,
            AutoBinWork,
            SortingMaterial,
            SortingDecisionRound,
            AutoTaskRequest,
        )
    for model in models:
        condition = model.task_id.in_(tasks)
        if model is AutoBinWork:
            condition = model.work_line_id == work_line_id
            if task_id is not None:
                condition &= model.task_id.in_(tasks)
            elif roller is not None:
                condition &= model.task_id.is_(None)
        if material_id is not None:
            if model is SortingMaterial:
                condition &= model.id == material_id
            elif model is SortingDecisionRound:
                condition &= model.material_id == material_id
            elif model in (AutoBinWork, SortingRack):
                owner_id = (
                    SortingMaterial.sorting_bin_id
                    if model is AutoBinWork
                    else SortingMaterial.sorting_rack_id
                )
                condition &= (
                    model.id
                    == select(owner_id)
                    .where(SortingMaterial.id == material_id, SortingMaterial.task_id.in_(tasks))
                    .scalar_subquery()
                )
            elif model in (AutoTaskRequest, AutoTaskInput):
                continue
        await session.execute(
            select(model.id).where(condition).order_by(model.id).with_for_update(nowait=nowait)
        )
    if roller is not None and material_id is None:
        await roller.lock_production_subjects(
            session, work_line_id, jobs, task_id=task_id, nowait=nowait
        )
    await dispatch.lock_admission_actions(session, job_ids=job_ids, nowait=nowait)
    current = await dispatch.admission_jobs(
        session,
        work_line_id=work_line_id,
        include_late_arrivals=roller is not None,
        task_id=task_id,
    )
    if tuple(sorted(job.id for job in current)) != original:
        raise RackLockSetChanged("original AUTO dispatch jobs changed during lock acquisition")
    if timing is not None:
        timing["all_locks_ms"] += (perf_counter() - started) * 1000
    if scope is not None:
        # Earlier successful admissions still hold their locks until outer commit.
        locked = frozenset(job_ids)
        if held is not None:
            locked |= covered
            if roller is None:
                roller = prior_roller
        cache[scope] = (roller, locked, bindings)
    return bindings
