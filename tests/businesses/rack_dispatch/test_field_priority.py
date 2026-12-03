from dataclasses import replace

from sqlalchemy import select

from app.businesses._components.rack_dispatch.models import RackJob
from app.core.identifiers import uuid7
from app.models import WorkLine, WorkLinePosition

from . import TaskGrant, origin, store


async def test_new_task_entry_ignores_old_task_physical_responsibility():
    async with store("sqlite+aiosqlite://", owner="smt_manual") as (factory, dispatch):
        async with factory.begin() as session:
            dispatch.task_admission = TaskGrant("old-task")
            old = await dispatch.register(session, replace(origin(), task_id="old-task"))
            assert await dispatch.prepare(
                session, job_id=old, kind="ENTER", source_ref="old-entry", face="90"
            )
            dispatch.task_admission = TaskGrant("task")
            old_job = await session.scalar(select(RackJob).where(RackJob.id == old))
            old_job.actual_position = {"kind": "RACK_POSITION", "location_code": "P"}
            old_job.position_action_id = "old-action"
            new = await dispatch.register(
                session, replace(origin(), source_ref="new-source", cycle_id=str(uuid7()))
            )
            new_job = await session.scalar(select(RackJob).where(RackJob.id == new))
            assert new_job.admission_order is not None, new_job.__dict__
            line = await session.get(WorkLine, 12)
            config = await session.scalar(
                select(WorkLinePosition).where(
                    WorkLinePosition.work_line_id == 12,
                    WorkLinePosition.position_code == "P",
                )
            )
            assert line.business_code == "smt_manual" and config is not None
            assert not await dispatch.has_position_conflict(
                session, point=new_job.point, ignore_task_id=new_job.task_id
            )
            assert await dispatch.point_vacant_for_entry(
                session,
                point=new_job.point,
                rack_id=new_job.rack_id,
                exclude_job_id=new_job.id,
                ignore_task_id=new_job.task_id,
                allow_unobserved=True,
            )
            assert (new_job.work_line_id, new_job.task_id) == (12, "task")
            assert await dispatch.task_admission.allows_task_entry(
                session, work_line_id=new_job.work_line_id, task_id=new_job.task_id
            )
            assert await dispatch._entry_available(session, new_job)
            assert await dispatch.prepare(
                session, job_id=new, kind="ENTER", source_ref="new-entry", face="90"
            )
