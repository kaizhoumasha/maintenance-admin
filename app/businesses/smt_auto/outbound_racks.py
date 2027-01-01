"""Ordered RETURN and original TRANSFER grants through the public rack boundary."""

from dataclasses import asdict

from sqlalchemy import select

from app.businesses._components.rack_dispatch.contracts import JobOrigin
from app.integrations.wms_transport import TransportCaller
from app.models import WorkLine

from .intent import intent_id
from .locking import lock_line
from .models import (
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoTask,
    AutoTaskInput,
)
from .rack_ports import AutoRackPorts, RackAuthorization


class OutboundRacks:
    def __init__(self, outbound):
        self.outbound = outbound
        self.dispatch = outbound.dispatch
        self.ports = AutoRackPorts(self.dispatch, outbound=outbound)

    async def _enter(self, session, task, binding, *, source_kind, point, rack_id, face, auth):
        origin = JobOrigin(
            source_kind,
            auth.source_ref,
            task.work_line_id,
            rack_id,
            task.task_id,
            task.workline_code,
            point,
            face,
            TransportCaller(str(task.work_line_id)),
            intent_id(
                session,
                "outbound.rack",
                task.task_id,
                [source_kind, auth.source_ref, point, face, rack_id],
            ),
            asdict(binding),
        )
        job_id = await self.ports.register(
            session, origin, authorization=auth, original_binding=binding
        )
        if job_id:
            await self.ports.prepare(
                session,
                job_id=job_id,
                kind="ENTER",
                authorization=auth,
                face=face,
                original_binding=binding,
            )
        return job_id

    async def _advance_pending_jobs(self, session, task, now_ms):
        for job in await self.dispatch.jobs(
            session,
            work_line_id=task.work_line_id,
            source_kinds=("AUTO_OUTBOUND_RETURN", "AUTO_OUTBOUND_TARGET"),
            task_id=task.task_id,
            pending=True,
        ):
            await self.ports.advance(session, job_id=job.id, now_ms=now_ms)

    async def advance(self, session, *, task_id, now_ms):
        task = await session.get(AutoTask, task_id)
        if task is None or task.business_type != "outbound":
            return
        bindings = await lock_line(session, self.dispatch, task.work_line_id, task_id=task.task_id)
        await self._advance_pending_jobs(session, task, now_ms)
        line = await session.get(WorkLine, task.work_line_id)
        binding = next((b for b in bindings.values() if b and b.device_role == "RACK_ARM"), None)
        if (
            task.status not in ("PREPARING", "EXECUTING")
            or line is None
            or not line.is_enabled
            or binding is None
        ):
            return
        points = line.position_bindings
        if (
            not points.get("RETURN_RACK")
            or not points.get("TRANSFER_RACK")
            or points["RETURN_RACK"] == points["TRANSFER_RACK"]
        ):
            return
        jobs = list(
            await self.dispatch.jobs(
                session,
                work_line_id=task.work_line_id,
                source_kinds=("AUTO_OUTBOUND_RETURN", "AUTO_OUTBOUND_TARGET"),
                pending=True,
            )
        )
        active = [j for j in jobs if j.state not in ("COMPLETED", "WITHDRAWN", "NOT_ARRIVED")]
        members = list(
            await session.scalars(
                select(AutoOutboundSourceMember)
                .where(AutoOutboundSourceMember.task_id == task_id)
                .order_by(
                    AutoOutboundSourceMember.plan_revision,
                    AutoOutboundSourceMember.rack_array_index,
                    AutoOutboundSourceMember.rack_face,
                    AutoOutboundSourceMember.id,
                )
            )
        )
        plan_inputs = list(
            await session.scalars(
                select(AutoTaskInput)
                .where(AutoTaskInput.task_id == task_id, AutoTaskInput.disposition == "APPLIED")
                .order_by(AutoTaskInput.applied_plan_revision)
            )
        )
        for member in members:
            if await self.outbound.face_source_terminal(session, member):
                if await self.outbound.face_closed(session, member):
                    member.terminal_basis = member.terminal_basis or dict(kind="NORMAL_REPORTED")
                    member.terminal_at_ms = member.terminal_at_ms or now_ms
                continue
            if member.withdrawn_at_ms is not None or member.withdrawn_by_input_id is not None:
                continue
            if member.rack_job_id:
                if member.arrived_at_ms is not None:
                    await self.outbound.work_plans.start_return_face(
                        session, work_line_id=task.work_line_id, member_id=member.id, now_ms=now_ms
                    )
                    await self.outbound.work_plans.consume_return_face(
                        session, work_line_id=task.work_line_id, member_id=member.id, now_ms=now_ms
                    )
                break
            auth = RackAuthorization("OUTBOUND_MEMBER", member.id)
            occupants = [j for j in active if j.origin.point == points["RETURN_RACK"]]
            if not occupants:
                await self._enter(
                    session,
                    task,
                    binding,
                    source_kind="AUTO_OUTBOUND_RETURN",
                    point=points["RETURN_RACK"],
                    rack_id=member.rack_id,
                    face=member.rack_face,
                    auth=auth,
                )
            elif len(occupants) == 1:
                job = occupants[0]
                earlier = [m for m in members if m.rack_job_id == job.id]
                if (
                    job.origin.task_id == task_id
                    and job.origin.rack_id == member.rack_id
                    and earlier
                    and all(
                        [
                            await self.outbound.face_source_terminal(session, m)
                            or self.ports._withdrawn(m, plan_inputs)
                            for m in earlier
                        ]
                    )
                    and await self.outbound.source_clear(session, job_id=job.id)
                    and not any(a.kind == "DEPART" for a in job.actions)
                ):
                    await self.ports.prepare(
                        session,
                        job_id=job.id,
                        kind="ROTATE",
                        authorization=auth,
                        face=member.rack_face,
                        original_binding=binding,
                    )
            break
        target_jobs = [j for j in active if j.origin.point == points["TRANSFER_RACK"]]
        target_registered = False
        target_input = next(
            (item for item in plan_inputs if item.effective_request.get("target_rack")),
            None,
        )
        if target_input and target_input.target_job_id is None:
            target = target_input.effective_request["target_rack"]
            if set(target) == {"rack_id", "rack_face"}:
                target_registered = bool(
                    await self._enter(
                        session,
                        task,
                        binding,
                        source_kind="AUTO_OUTBOUND_TARGET",
                        point=points["TRANSFER_RACK"],
                        rack_id=target["rack_id"],
                        face=target["rack_face"],
                        auth=RackAuthorization("FIRST_TARGET", target_input.id),
                    )
                )
        elif target_input and target_input.target_job_id is not None:
            target = target_input.effective_request.get("target_rack")
            target_job = next(
                (job for job in target_jobs if job.id == target_input.target_job_id), None
            )
            if (
                target_job is not None
                and target_job.origin.rack_id == target.get("rack_id")
                and target_job.origin.point == points["TRANSFER_RACK"]
                and target_input.target_preparation_action_id is None
                and set(target) == {"rack_id", "rack_face"}
            ):
                target_registered = bool(
                    await self.ports.prepare(
                        session,
                        job_id=target_job.id,
                        kind="ENTER",
                        authorization=RackAuthorization("FIRST_TARGET", target_input.id),
                        face=target["rack_face"],
                        original_binding=binding,
                    )
                )
        for plate in await session.scalars(
            select(AutoOutboundPlate)
            .where(
                AutoOutboundPlate.task_id == task_id,
                AutoOutboundPlate.parent_cancelled_at_ms.is_(None),
                AutoOutboundPlate.business_status == "OPEN",
                AutoOutboundPlate.final_decision_round_id.is_not(None),
                AutoOutboundPlate.put_call_key.is_(None),
            )
            .order_by(AutoOutboundPlate.id)
        ):
            if plate.source_arrival_snapshot.get("pending_platform_scan"):
                continue
            round_ = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
            data = (round_.response_snapshot or {}).get("data", {}) if round_ else {}
            preparation = data.get("target_preparation")
            if data.get("result") != "ACCEPT" or target_registered:
                continue
            if not await self.outbound.platform_clear(session, plate):
                continue
            target = data["target_locator"]
            auth = RackAuthorization("PLATE_TARGET", plate.id)
            earlier_plates = await session.scalars(
                select(AutoOutboundPlate).where(
                    AutoOutboundPlate.task_id == task_id,
                    AutoOutboundPlate.id < plate.id,
                )
            )
            wait_for_earlier = False
            for earlier in earlier_plates:
                if (
                    earlier.report_message_id is not None
                    and earlier.report_consumed_at_ms is None
                    and not await self.outbound.closed(session, earlier)
                ):
                    wait_for_earlier = True
                    break
            if wait_for_earlier:
                continue
            target_jobs = [
                job
                for job in await self.dispatch.jobs(
                    session,
                    work_line_id=task.work_line_id,
                    source_kinds=("AUTO_OUTBOUND_TARGET",),
                )
                if job.origin.task_id == task.task_id
                and job.origin.point == points["TRANSFER_RACK"]
                and job.origin.rack_id == target["rack_id"]
                and job.state == "ACTIVE"
                and job.pending
            ]
            if (
                preparation == "ROTATE"
                and len(target_jobs) == 1
                and target_jobs[0].origin.rack_id == target["rack_id"]
            ):
                await self.ports.prepare(
                    session,
                    job_id=target_jobs[0].id,
                    kind="ROTATE",
                    authorization=auth,
                    face=target["rack_face"],
                    original_binding=binding,
                )
            elif preparation in (None, "REPLACE") and not target_jobs:
                if not await self._enter(
                    session,
                    task,
                    binding,
                    source_kind="AUTO_OUTBOUND_TARGET",
                    point=points["TRANSFER_RACK"],
                    rack_id=target["rack_id"],
                    face=target["rack_face"],
                    auth=auth,
                ):
                    continue
            elif (
                preparation in (None, "REPLACE")
                and len(target_jobs) == 1
                and plate.target_preparation_action_id is None
            ):
                await self.ports.prepare(
                    session,
                    job_id=target_jobs[0].id,
                    kind="ENTER",
                    authorization=auth,
                    face=target["rack_face"],
                    original_binding=binding,
                )
            elif (
                preparation is None
                and any(
                    job.id == plate.target_rack_job_id and job.origin.source_ref == auth.source_ref
                    for job in target_jobs
                )
                and plate.target_preparation_action_id is None
            ):
                await self.ports.prepare(
                    session,
                    job_id=plate.target_rack_job_id,
                    kind="ENTER",
                    authorization=auth,
                    face=target["rack_face"],
                    original_binding=binding,
                )
            elif preparation is None:
                continue
            break
        await self._advance_pending_jobs(session, task, now_ms)
        await session.flush()
