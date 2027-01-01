"""Outbound original plate production; caller owns the ordered SSI transaction."""

from decimal import Decimal

from pydantic import ValidationError
from sqlalchemy import and_, or_, select

from app.integrations.ecs_callback import EventApplicationRef
from app.integrations.ecs_command import CommandOwner
from app.integrations.ecs_command.contracts import ResultEnvelope
from app.models import WorkLine

from . import material_state
from ._execution_facts import (
    arrival_is_open,
    ensure_exception_cleared,
    observe_arm_result,
    read_decision,
    read_movement_report,
)
from .ecs_command import ArmResult, PickAndPut
from .inbound import PhysicalSettings
from .inbound_contracts import Scan
from .intent import intent_id
from .locking import lock_line
from .material_cancel import drain_decisions, drain_material
from .models import (
    AutoBinWork,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoSupplyMember,
    AutoTask,
    AutoTaskInput,
)
from .outbound_contracts import EMPTY_DECISION, validate_material_decision
from .request.outbound_bin_material_decide_v1 import MaterialDecide as BinDecide
from .request.outbound_material_movement_report_v1 import MovementReport
from .request.outbound_rackslot_material_decide_v1 import MaterialDecide as RackDecide
from .work_plan_contracts import DECISIONS as PLANS
from .work_plan_contracts import Wait, size_inch_value
from .work_plans import WorkPlans, outbound_locator_closed, recorded_bin_recheck

OWNER = CommandOwner("smt_auto")
REPORT = "outbound.material.movement_report@v1"
EMPTY = "outbound.source.empty_decide@v1"
SCAN = {"location_id": "STATION_SCAN", "location_type": "SCAN_PLATFORM"}
NG = {"location_id": "STATION_NG", "location_type": "SCAN_NG"}


def _is_no_read(barcode: str | None) -> bool:
    return (barcode or "").strip().casefold() in ("", "noread")


class Outbound:
    def __init__(self, requests, ecs, dispatch, roller, *, settings=()):
        values = (settings,) if isinstance(settings, PhysicalSettings) else tuple(settings)
        if any(not isinstance(item, PhysicalSettings) for item in values) or len(
            {item.work_line_id for item in values}
        ) != len(values):
            raise ValueError("unique explicit physical settings required")
        self.settings = {item.work_line_id: item for item in values}
        self.requests, self.ecs, self.dispatch, self.roller = requests, ecs, dispatch, roller
        self.work_plans = WorkPlans(requests, dispatch)
        self.work_plans.outbound = self
        self.work_plans.roller = roller

    async def _result(self, session, plate, phase, *, empty=False):
        code = getattr(plate, f"{phase}_command_code")
        key = getattr(plate, f"{phase}_call_key")
        snapshot = plate.source_arrival_snapshot or {}
        command = snapshot.get(f"{phase}_command", {})
        return await self._arm_result(
            session,
            plate=plate,
            key=key,
            code=code,
            device_code=command.get("device_code"),
            phase=phase,
            empty=empty,
        )

    async def _arm_result(self, session, *, plate=None, key, code, device_code, phase, empty=False):
        if not code or not key or not device_code:
            return None
        view = await self.ecs.get_by_call(session, owner=OWNER, call_key=key)
        result = data = None
        if (
            view is not None
            and view.command_code == code
            and view.device_code == device_code
            and view.task_type == "PICK_AND_PUT"
            and view.result is not None
        ):
            try:
                result = ResultEnvelope.model_validate(view.result)
                data = ArmResult.model_validate(result.data)
            except (ValidationError, TypeError):
                pass
        if (
            view is not None
            and view.command_code == code
            and view.device_code == device_code
            and view.task_type == "PICK_AND_PUT"
            and view.status == "FAILED"
            and view.result is not None
        ):
            if not empty:
                if data is None or data.pick_and_put_result != "PICK_EMPTY":
                    if plate is not None:
                        await ensure_exception_cleared(
                            self.ecs,
                            session,
                            plate,
                            owner=OWNER,
                            command_code=code,
                            device_code=device_code,
                        )
                return None
        if (
            view is None
            or view.command_code != code
            or view.status != ("FAILED" if empty else "SUCCEEDED")
            or view.device_code != device_code
            or view.task_type != "PICK_AND_PUT"
            or view.hold_reason
            or view.result is None
        ):
            return None
        if result is None or data is None:
            return None
        if phase == "put" and data.model_fields_set != {"actual_qty", "pick_and_put_result"}:
            return None
        if (
            result.command_code != code
            or result.device_code != view.device_code
            or result.result != ("FAILED" if empty else "SUCCESS")
            or data.actual_qty != (0 if empty else 1)
            or data.pick_and_put_result != ("PICK_EMPTY" if empty else "PUT_FINISHED")
        ):
            return None
        return result

    async def accept_platform_scan(self, ctx, payload):
        # The receiver's binding resolver holds the WorkLine and scanner locks.
        active = and_(
            AutoOutboundPlate.pending,
            AutoTask.status.in_(("EXECUTING", "CANCELLED")),
            AutoBinWork.terminal_at_ms.is_(None),
        )
        eligible = (
            or_(active, AutoOutboundPlate.put_command_code.is_not(None))
            if payload.scan_revision > 1
            else active
        )
        plates = (
            await ctx.session.scalars(
                select(AutoOutboundPlate)
                .join(AutoTask, AutoTask.task_id == AutoOutboundPlate.task_id)
                .outerjoin(AutoBinWork, AutoBinWork.id == AutoOutboundPlate.bin_work_id)
                .where(
                    AutoOutboundPlate.pick_command_code == payload.previous_command_code,
                    eligible,
                    AutoTask.work_line_id == ctx.work_line_id,
                    AutoTask.business_type == "outbound",
                    or_(
                        and_(
                            AutoOutboundPlate.bin_work_id.is_(None),
                            AutoOutboundPlate.source_member_id.is_not(None),
                        ),
                        and_(
                            AutoBinWork.task_id == AutoTask.task_id,
                            AutoBinWork.work_line_id == ctx.work_line_id,
                        ),
                    ),
                )
                .limit(2)
                .with_for_update(of=AutoOutboundPlate)
            )
        ).all()
        if len(plates) != 1:
            ctx.note("PLATFORM_SCAN_PICK_NOT_FOUND")
            return
        plate = plates[0]
        if plate.parent_cancelled_at_ms is not None:
            return True
        snapshot = plate.source_arrival_snapshot
        command = snapshot.get("pick_command", {})
        params = command.get("params", {})
        source_type = "BIN" if plate.bin_work_id is not None else "FIVE_LAYER_RACK"
        if (
            params.get("source", {}).get("location_type") != source_type
            or params.get("target") != SCAN
            or command.get("platform_scanner_id", ctx.binding.device_id) != ctx.binding.device_id
        ):
            ctx.note("PLATFORM_SCAN_PICK_MISMATCH")
            return

        event_id = command.get("platform_scan_event_id")
        scan = (payload.barcode, ctx.timestamp, payload.thickness_mm)
        revision = command.get("platform_scan_revision", 1)
        if payload.scan_revision < revision:
            ctx.note("PLATFORM_SCAN_STALE_REVISION")
            return
        if payload.scan_revision > revision:
            if (
                event_id is None
                or payload.scan_revision != revision + 1
                or plate.scanned_at_ms is None
                or ctx.timestamp <= plate.scanned_at_ms
            ):
                ctx.note("PLATFORM_SCAN_REVISION_MISMATCH")
                return
            if plate.put_command_code is not None:
                ctx.note("PLATFORM_SCAN_AFTER_PUT_MISMATCH")
                return
            if plate.final_decision_round_id is not None:
                ctx.note("PLATFORM_SCAN_CONFLICT")
                return
            pending = snapshot.get("pending_platform_scan")
            if _is_no_read(payload.barcode):
                if (
                    not _is_no_read(plate.barcode)
                    or pending is not None
                    or plate.put_command_code is not None
                    or await self._material_rounds(ctx.session, plate)
                ):
                    ctx.note("PLATFORM_SCAN_NO_READ")
                    return
                # Older scanners may version failed attempts before reporting the first read.
                plate.barcode, plate.scanned_at_ms = scan[:2]
                plate.source_arrival_snapshot = {
                    **snapshot,
                    "pick_command": {
                        **command,
                        "platform_scan_event_id": ctx.receipt_id,
                        "platform_scan_revision": payload.scan_revision,
                        "platform_scan_thickness_mm": payload.thickness_mm,
                    },
                }
                ctx.bind_application(
                    EventApplicationRef(
                        "AUTO_OUTBOUND_PLATE",
                        str(plate.id),
                        ctx.receipt_id,
                        predecessor_event_id=event_id,
                    )
                )
                return
            if (
                pending is not None
                and (pending["barcode"], pending["timestamp"], pending["thickness_mm"]) != scan
            ):
                ctx.note("PLATFORM_SCAN_CONFLICT")
                return
            if pending is None:
                pending = dict(
                    event_id=ctx.receipt_id,
                    revision=payload.scan_revision,
                    barcode=payload.barcode,
                    timestamp=ctx.timestamp,
                    thickness_mm=payload.thickness_mm,
                )
                plate.source_arrival_snapshot = {**snapshot, "pending_platform_scan": pending}
            ctx.bind_application(
                EventApplicationRef(
                    "AUTO_OUTBOUND_PLATE",
                    str(plate.id),
                    pending["event_id"],
                    predecessor_event_id=event_id,
                )
            )
            return
        if (event_id is not None or plate.pick_consumed_at_ms is not None) and (
            plate.barcode,
            plate.scanned_at_ms,
        ) != scan:
            ctx.note("PLATFORM_SCAN_CONFLICT")
            return
        if event_id is None:
            if plate.bin_work_id is None:
                pick = await self._result(ctx.session, plate, "pick")
                if (
                    pick is not None
                    and not _is_no_read(pick.data.get("barcode"))
                    and (pick.data["barcode"], pick.data["scanned_at"]) != scan
                ):
                    ctx.note("PLATFORM_SCAN_CONFLICT")
            event_id = ctx.receipt_id
            plate.barcode, plate.scanned_at_ms = scan[:2]
            plate.source_arrival_snapshot = {
                **snapshot,
                "pick_command": {
                    **command,
                    "platform_scan_event_id": event_id,
                    "platform_scan_thickness_mm": payload.thickness_mm,
                },
            }
        ctx.bind_application(EventApplicationRef("AUTO_OUTBOUND_PLATE", str(plate.id), event_id))

    @staticmethod
    def _material_stage(plate, revision=None):
        if revision is None:
            revision = plate.source_arrival_snapshot["pick_command"].get(
                "platform_scan_revision", 1
            )
        base = f"plate:{plate.id}:material"
        return base if revision == 1 else f"{base}:scan:{revision}"

    async def _material_rounds(self, session, plate):
        return list(
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(
                    AutoOutboundDecisionRound.plate_id == plate.id,
                    AutoOutboundDecisionRound.purpose == "MATERIAL_DECIDE",
                    AutoOutboundDecisionRound.stage_key == self._material_stage(plate),
                )
                .order_by(AutoOutboundDecisionRound.round_no)
            )
        )

    async def _apply_platform_scan_correction(self, session, plate, pending, context):
        data = {
            **context,
            "barcode": pending["barcode"],
            "scanned_at": pending["timestamp"],
            "thickness_mm": pending["thickness_mm"],
        }
        identity = intent_id(session, "outbound.rescan", plate.id, data, pending["event_id"])
        if plate.bin_work_id is not None:
            operation, request = "outbound.bin.material.decide@v1", BinDecide(**data)
        else:
            operation, request = "outbound.rackslot.material.decide@v1", RackDecide(**data)
        ref = await self.requests.send(session, request, operation_id=identity)
        snapshot = {**plate.source_arrival_snapshot}
        del snapshot["pending_platform_scan"]
        snapshot["pick_command"] = {
            **snapshot["pick_command"],
            "platform_scan_event_id": pending["event_id"],
            "platform_scan_revision": pending["revision"],
            "platform_scan_thickness_mm": pending["thickness_mm"],
        }
        plate.source_arrival_snapshot = snapshot
        plate.barcode, plate.scanned_at_ms = pending["barcode"], pending["timestamp"]
        decision = AutoOutboundDecisionRound(
            flow_kind=plate.flow_kind,
            task_id=plate.task_id,
            plate_id=plate.id,
            purpose="MATERIAL_DECIDE",
            stage_key=self._material_stage(plate),
            round_no=1,
            operation=operation,
            operation_id=identity,
            message_id=ref.message_id,
            request_data=data,
            unresolved=True,
        )
        session.add(decision)
        await session.flush()
        material_state.decision_requested(plate, decision)
        await session.flush()

    async def _pick_scan(self, session, plate, *, correcting=False):
        pick = await self._result(session, plate, "pick")
        if pick is None:
            return None
        command = plate.source_arrival_snapshot["pick_command"]
        if "platform_scan_event_id" in command:
            if (
                plate.bin_work_id is None
                and not correcting
                and command.get("platform_scan_revision", 1) == 1
                and not _is_no_read(pick.data.get("barcode"))
                and (pick.data["barcode"], pick.data["scanned_at"])
                != (plate.barcode, plate.scanned_at_ms)
            ):
                return None
            data = {**pick.data, "barcode": plate.barcode, "scanned_at": plate.scanned_at_ms}
        elif plate.bin_work_id is not None and "platform_scanner_id" in command:
            return None
        else:
            data = pick.data
        try:
            return Scan.model_validate(data)
        except ValidationError:
            return None

    async def _grant(self, session, plate, *, new_pick=False):
        if plate.grant_kind == "EMPTY_RETRY":
            grant = await session.get(AutoOutboundDecisionRound, plate.grant_round_id)
            parent = (
                await session.get(AutoOutboundPlate, grant.plate_id)
                if grant is not None and grant.plate_id is not None
                else None
            )
            return bool(
                parent
                and parent.id < plate.id
                and parent.final_decision_round_id == grant.id
                and plate.grant_snapshot == (grant.response_snapshot or {}).get("data")
                and plate.task_id == parent.task_id
                and plate.bin_work_id == parent.bin_work_id
                and plate.source_member_id == parent.source_member_id
                and plate.source_rack_job_id == parent.source_rack_job_id
                and plate.source_preparation_action_id == parent.source_preparation_action_id
                and plate.source_locator == parent.source_locator
                and plate.source_params == parent.source_params
                and self._arrival_context(plate) == self._arrival_context(parent)
                and await self._grant(session, parent, new_pick=new_pick)
                and await self._empty_closed(session, parent) == "RETRY"
            )
        if plate.grant_kind != "WORK_PLAN":
            return False
        grant = await session.get(AutoOutboundDecisionRound, plate.grant_round_id)
        if (
            grant is None
            or grant.task_id != plate.task_id
            or grant.purpose != "WORK_PLAN"
            or grant.unresolved
            or grant.consumed_at_ms is None
        ):
            return False
        if plate.bin_work_id is not None:
            work = await session.get(AutoBinWork, plate.bin_work_id)
            if (
                work is None
                or work.task_id != plate.task_id
                or grant.bin_work_id != work.id
                or grant.operation != "outbound.bin.work_plan@v1"
                or grant.request_data
                != dict(task_id=plate.task_id, bin_code=work.bin_code, scanned_at=work.scanned_at)
                or plate.source_locator.get("bin_code") != work.bin_code
            ):
                return False
        else:
            member = await session.get(AutoOutboundSourceMember, plate.source_member_id)
            if (
                member is None
                or member.task_id != plate.task_id
                or grant.operation != "outbound.return_rack.work_plan@v1"
                or grant.source_preparation_action_id != member.preparation_action_id
                or plate.source_rack_job_id != member.rack_job_id
                or plate.source_preparation_action_id != member.preparation_action_id
                or grant.request_data
                != dict(
                    task_id=plate.task_id,
                    rack_id=member.rack_id,
                    rack_face=member.rack_face,
                    arrived_at=member.arrived_at_ms,
                )
            ):
                return False
        if new_pick and not await self._work_plan_pick_ready(session, plate, grant):
            return False
        result = await read_decision(self.requests, session, grant)
        ready = plate.grant_snapshot
        if (
            result is None
            or result.response_data != ready
            or ready != (grant.response_snapshot or {}).get("data")
            or ready.get("result") != "READY"
        ):
            return False
        try:
            plan = PLANS["bin" if plate.bin_work_id else "rack"].validate_python(ready)
        except (ValueError, TypeError):
            return False
        ready = plan.model_dump()
        fields = {k: ready[k] for k in type(plan).model_fields if k != "result"}
        locator = {k: v for k, v in plate.source_locator.items() if k not in ("type", "bin_code")}
        source_params = dict(plate.source_params)
        if "size_inch" not in source_params:
            try:
                source_params["size_inch"] = size_inch_value(source_params)
            except (KeyError, TypeError, ValueError):
                return False
        return fields == {**locator, **source_params}

    async def _work_plan_pick_ready(self, session, plate, round_):
        # WAIT keeps the same exception trigger, even though each evaluation has a new ID.
        while (
            round_.normal_continuation or round_.trigger_plate_id is None
        ) and round_.previous_round_id is not None:
            previous = await session.get(AutoOutboundDecisionRound, round_.previous_round_id)
            if (
                previous is None
                or previous.round_no + 1 != round_.round_no
                or previous.task_id != round_.task_id
                or previous.stage_key != round_.stage_key
                or previous.purpose != "WORK_PLAN"
                or previous.operation != round_.operation
                or previous.bin_work_id != round_.bin_work_id
                or previous.source_preparation_action_id != round_.source_preparation_action_id
                or previous.request_data != round_.request_data
            ):
                return False
            if await self._recorded_wait(session, previous):
                if previous.normal_continuation != round_.normal_continuation:
                    return False
            elif previous.wait_recorded_at_ms is not None:
                return False
            elif round_.normal_continuation:
                return bool(
                    not previous.unresolved
                    and previous.consumed_at_ms is not None
                    and (previous.response_snapshot or {}).get("data", {}).get("result") == "READY"
                )
            elif not await self.work_plans.corrected_rack_ready(session, previous, round_):
                return False
            round_ = previous
        if round_.trigger_plate_id is None:
            return not round_.normal_continuation and round_.round_no == 1
        return await self.work_plans._outbound_trigger(
            session,
            plate.task_id,
            round_.trigger_plate_id,
            bin_work_id=plate.bin_work_id,
            source_member_id=plate.source_member_id,
            before_plate_id=plate.id,
        )

    async def _source_ready(self, session, task, plate, bindings):
        if await outbound_locator_closed(
            session,
            task_id=task.task_id,
            bin_work_id=plate.bin_work_id,
            source_member_id=plate.source_member_id,
            locator=plate.source_locator,
            before_plate_id=plate.id,
        ):
            return False
        if plate.bin_work_id:
            work = await session.get(AutoBinWork, plate.bin_work_id)
            return bool(
                work
                and work.task_id == task.task_id
                and work.business_type == "outbound"
                and not work.production_hold_reason
                and not work.terminal_basis
                and await arrival_is_open(self.roller, session, work)
            )
        member = await session.get(AutoOutboundSourceMember, plate.source_member_id)
        if (
            member is None
            or member.task_id != task.task_id
            or member.terminal_basis
            or member.withdrawn_at_ms is not None
            or member.withdrawn_by_input_id is not None
        ):
            return False
        proof = await self.work_plans._source(
            session, task, member, inbound=False, current_bindings=bindings
        )
        return (
            proof is not None
            and proof == self._arrival_context(plate)
            and proof["rack_job_id"] == plate.source_rack_job_id
            and proof["preparation_action_id"] == plate.source_preparation_action_id
        )

    async def _target_ready(self, session, task, plate, bindings):
        target = plate.target_snapshot or {}
        jobs = await self.dispatch.jobs(
            session, work_line_id=task.work_line_id, source_kinds=("AUTO_OUTBOUND_TARGET",)
        )
        role = next((b for b in bindings.values() if b and b.device_role == "RACK_ARM"), None)
        if role is None:
            return False
        eligible = []
        for job in jobs:
            if plate.target_rack_job_id is not None and plate.target_rack_job_id != job.id:
                continue
            action = next((a for a in job.actions if a.id == job.position_action_id), None)
            point = {"kind": "RACK_POSITION", "location_code": job.origin.point}
            resources = job.origin.resources
            if (
                job.origin.task_id == task.task_id
                and job.origin.rack_id == target.get("rack_id")
                and job.state == "ACTIVE"
                and not job.release_requested
                and job.review_reason is None
                and action
                and action.kind in ("ENTER", "ROTATE")
                and action.phase == "APPLIED"
                and action.outcome
                and action.outcome.get("status") == "SUCCEEDED"
                and action.actual_position == point
                and action.target == point
                and action.actual_face == target.get("rack_face")
                and action.target_face == target.get("rack_face")
                and job.actual_position == point
                and job.actual_face == target.get("rack_face")
                and job.current_action_id == action.id
                and resources.get("device_id") == role.device_id
                and resources.get("device_code") == role.device_code
                and resources.get("device_version") == role.device_version
                and resources.get("device_role") == role.device_role
                and resources.get("work_line_id") == role.work_line_id
                and resources.get("business_code") == role.business_code
                and resources.get("position_bindings", {}).get("TRANSFER_RACK") == job.origin.point
                and role.position_bindings.get("TRANSFER_RACK") == job.origin.point
            ):
                eligible.append((job, action))
        if len(eligible) != 1:
            return False
        job, action = eligible[0]
        final = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
        preparation = (
            (final.response_snapshot or {}).get("data", {}).get("target_preparation")
            if final
            else None
        )
        if preparation is not None and (
            action.source_ref != f"PLATE_TARGET:{plate.id}"
            or action.kind != ("ROTATE" if preparation == "ROTATE" else "ENTER")
        ):
            return False
        if plate.target_preparation_action_id not in (None, action.id):
            return False
        plate.target_rack_job_id, plate.target_preparation_action_id = job.id, action.id
        return True

    async def _pick_role(self, session, task, plate, bindings, scanner):
        is_bin = plate.bin_work_id is not None
        if task.status != "EXECUTING" or plate.parent_cancelled_at_ms is not None:
            return None
        if is_bin and (scanner is None or scanner.device_role != "PLATFORM_SCANNER"):
            return None
        role_name = "BIN_ARM" if is_bin else "RACK_ARM"
        role = next((b for b in bindings.values() if b and b.device_role == role_name), None)
        if (
            role
            and await self._grant(session, plate, new_pick=True)
            and await self._source_ready(session, task, plate, bindings)
        ):
            return role
        return None

    async def _bin_normal_ready(self, session, plate):
        if plate.grant_kind != "WORK_PLAN":
            return False
        round_ = await session.get(AutoOutboundDecisionRound, plate.grant_round_id)
        return bool(round_ and round_.normal_continuation)

    @staticmethod
    def _pick_priority(plate, normal):
        if plate.bin_work_id is None:
            return (1, plate.id)
        return (0 if normal or plate.grant_kind == "EMPTY_RETRY" else 2, plate.id)

    async def _rack_put_accepted(self, session, plate, rack_arm_code):
        put = (plate.source_arrival_snapshot or {}).get("put_command", {})
        params = put.get("params", {})
        if (
            not rack_arm_code
            or put.get("device_code") != rack_arm_code
            or params.get("source") != SCAN
            or params.get("target", {}).get("location_type") != "FIVE_LAYER_RACK"
            or not plate.put_call_key
            or not plate.put_command_code
        ):
            return False
        view = await self.ecs.get_by_call(session, owner=OWNER, call_key=plate.put_call_key)
        return bool(
            view
            and view.command_code == plate.put_command_code
            and view.device_code == rack_arm_code
            and view.task_type == "PICK_AND_PUT"
            and view.ack_received
            and view.delivery_status == "DONE"
            and view.status == "WAITING_RESULT"
            and not view.hold_reason
        )

    async def _platform_handoff(self, session, work_line_id, plate, devices, normal):
        rack_arm_code = devices.get("RACK_ARM")
        outstanding = await session.scalars(
            select(AutoOutboundPlate)
            .join(AutoTask, AutoTask.task_id == AutoOutboundPlate.task_id)
            .where(
                AutoTask.work_line_id == work_line_id,
                AutoOutboundPlate.task_id == plate.task_id,
                AutoOutboundPlate.parent_cancelled_at_ms.is_(None),
                AutoOutboundPlate.pick_command_code.is_not(None),
                AutoOutboundPlate.put_consumed_at_ms.is_(None),
                AutoOutboundPlate.empty_observation.is_(None),
            )
        )
        handoff = None
        for original in outstanding:
            if original.task_id != plate.task_id:
                continue
            pipelined = False
            if (
                normal
                and original.execution_state
                in ("AT_SCAN", "TARGET_PREPARING", "PUT_PENDING", "PUTTING")
                and original.pick_consumed_at_ms is not None
                and original.bin_work_id == plate.bin_work_id
                and original.source_member_id == plate.source_member_id
            ):
                grant = await session.get(AutoOutboundDecisionRound, plate.grant_round_id)
                pipelined = grant.trigger_plate_id == original.id
                if pipelined and original.put_command_code is None:
                    continue
            put = (original.source_arrival_snapshot or {}).get("put_command", {})
            if put.get("params", {}).get("source") == SCAN and await self._result(
                session, original, "put"
            ):
                continue
            if await self._result(session, original, "pick", empty=True):
                continue
            if (
                handoff is not None
                or not normal
                or plate.bin_work_id != original.bin_work_id
                or plate.task_id != original.task_id
                or not (
                    pipelined
                    and put.get("params", {}).get("source") == SCAN
                    and put.get("device_code")
                    and put["device_code"]
                    == devices.get("BIN_ARM" if put["params"].get("target") == NG else "RACK_ARM")
                    or await self._rack_put_accepted(session, original, rack_arm_code)
                )
            ):
                return False, None
            handoff = dict(
                key=original.put_call_key,
                code=original.put_command_code,
                device_code=put["device_code"],
            )
        return True, handoff

    async def platform_clear(self, session, plate):
        # A speculative PICK may predate its predecessor's PUT. Only physical
        # actions need the handoff, never the successor's scan or WMS decision.
        handoff = plate.source_arrival_snapshot["pick_command"].get("platform_handoff")
        if handoff is not None and await self._arm_result(session, phase="put", **handoff) is None:
            return False
        grant = await session.get(AutoOutboundDecisionRound, plate.grant_round_id)
        if grant is None or grant.task_id != plate.task_id:
            return False
        if not grant.normal_continuation or grant.trigger_plate_id is None:
            return True
        previous = await session.get(AutoOutboundPlate, grant.trigger_plate_id)
        if (
            previous is None
            or previous.task_id != plate.task_id
            or previous.bin_work_id != plate.bin_work_id
            or previous.source_member_id != plate.source_member_id
        ):
            return False
        # An acknowledged PUT captured at pick time may belong to an older plate.
        put = dict(
            key=previous.put_call_key,
            code=previous.put_command_code,
            device_code=previous.source_arrival_snapshot.get("put_command", {}).get("device_code"),
        )
        return put == handoff or await self._arm_result(session, phase="put", **put) is not None

    async def advance(self, session, *, work_line_id, plate_id, now_ms, timing=None):
        task_id = await session.scalar(
            select(AutoOutboundPlate.task_id).where(AutoOutboundPlate.id == plate_id)
        )
        if task_id is None:
            return None
        bindings = await lock_line(
            session,
            self.dispatch,
            work_line_id,
            timing=timing,
            task_id=task_id,
            material_id=plate_id,
        )
        return await self.advance_locked(
            session,
            work_line_id=work_line_id,
            plate_id=plate_id,
            now_ms=now_ms,
            bindings=bindings,
            timing=timing,
        )

    async def advance_locked(
        self, session, *, work_line_id, plate_id, now_ms, bindings, timing=None
    ):
        plate = await session.get(AutoOutboundPlate, plate_id)
        task = await session.get(AutoTask, plate.task_id) if plate else None
        if task is None or task.work_line_id != work_line_id or task.business_type != "outbound":
            return plate
        if task.status == "CANCELLED" and plate.parent_cancelled_at_ms is None:
            plate.parent_cancelled_at_ms = task.closed_at_ms or now_ms
            plate.parent_cancel_basis = {"kind": "TASK", "reason": task.cancel_reason}
        if plate.parent_cancelled_at_ms is not None:
            return await drain_material(session, self, plate, OWNER, now_ms)
        prior_pending = False
        if (plate.platform_scan_revision or 1) > 1 and plate.current_decision_round_id:
            prior_pending = await drain_decisions(
                session, self, plate, now_ms, superseded_only=True
            )
            if plate.business_status == "COMPLETED" and plate.target_kind == "RACK_SLOT":
                plate.pending = prior_pending
                return plate
        line = await session.get(WorkLine, work_line_id)
        settings = self.settings.get(work_line_id)
        enabled = bool(
            line
            and line.is_enabled
            and line.business_code == "smt_auto"
            and line.line_code == task.workline_code
            and settings
            and settings.work_line_version == line.version
        )
        if plate.pick_command_code is None:
            if not enabled:
                return plate
            scanner = bindings.get(line.device_bindings.get("PLATFORM_SCANNER"))
            role = await self._pick_role(session, task, plate, bindings, scanner)
            if role is None:
                return plate
            normal = await self._bin_normal_ready(session, plate)
            allowed, handoff = await self._platform_handoff(
                session, work_line_id, plate, line.device_bindings, normal
            )
            if not allowed:
                return plate
            candidates = await session.scalars(
                select(AutoOutboundPlate).where(
                    AutoOutboundPlate.task_id == task.task_id,
                    AutoOutboundPlate.pending.is_(True),
                    AutoOutboundPlate.pick_command_code.is_(None),
                )
            )
            priority = self._pick_priority(plate, normal)
            for candidate in candidates:
                candidate_normal = await self._bin_normal_ready(session, candidate)
                if self._pick_priority(candidate, candidate_normal) >= priority:
                    continue
                if handoff is not None and (
                    not candidate_normal or candidate.bin_work_id != plate.bin_work_id
                ):
                    continue
                if await self._pick_role(session, task, candidate, bindings, scanner):
                    return plate
            params = plate.source_params
            if plate.bin_work_id:
                source = dict(
                    location_id="STATION_WORK1",
                    location_type="BIN",
                    bin_type=str(params["bin_type"]),
                    bin_cell_location=params["cell_index"],
                    reel_layer=params["reel_layer"],
                    reel_thickness=params["reel_thickness"],
                    reel_diameter=size_inch_value(params),
                    reel_totalthickness=float(
                        Decimal(str(params["reel_thickness"])) * params["reel_layer"]
                    ),
                )
            else:
                source = dict(
                    location_id="STATION_B",
                    location_type="FIVE_LAYER_RACK",
                    **{k: plate.source_locator[k] for k in ("rack_id", "rack_face")},
                    rack_layer=str(params["rack_layer"]),
                    rack_column=str(params["rack_column"]),
                    reel_thickness=params["reel_thickness"],
                    reel_diameter=size_inch_value(params),
                )
            command = PickAndPut(source=source, target=SCAN)
            timeout = 0
            view = await self.ecs.create(
                session,
                owner=OWNER,
                call_key=plate.pick_call_key,
                device_code=role.device_code,
                timeout_ms=timeout,
                command=command,
            )
            material_state.command_created(plate, "pick", view.command_code)
            original = dict(
                device_code=role.device_code, timeout_ms=timeout, params=command.model_dump()
            )
            if scanner is not None and scanner.device_role == "PLATFORM_SCANNER":
                original["platform_scanner_id"] = scanner.device_id
            if handoff is not None:
                original["platform_handoff"] = handoff
            plate.source_arrival_snapshot = {
                **plate.source_arrival_snapshot,
                "pick_command": original,
            }
        await observe_arm_result(self.ecs, session, plate, "pick", owner=OWNER)
        pending_scan = plate.source_arrival_snapshot.get("pending_platform_scan")
        if pending_scan is not None and _is_no_read(pending_scan["barcode"]):
            pending_scan = None
        correcting = (
            pending_scan is not None
            and plate.put_command_code is None
            and plate.final_decision_round_id is None
        )
        scan = await self._pick_scan(session, plate, correcting=correcting)
        if scan is None:
            empty = await self._result(session, plate, "pick", empty=True)
            if empty is not None and await self._grant(session, plate):
                await self._empty(
                    session, task, plate, empty, now_ms, allow_continue=enabled, bindings=bindings
                )
            return plate
        no_read = _is_no_read(scan.barcode)
        if plate.pick_consumed_at_ms is None and (not no_read or correcting):
            plate.pick_consumed_at_ms = now_ms
            plate.barcode, plate.scanned_at_ms = scan.barcode, scan.scanned_at
        context = {k: v for k, v in plate.source_locator.items() if k != "type"}
        context.update(
            task_id=plate.task_id,
            barcode=scan.barcode,
            scanned_at=scan.scanned_at,
            thickness_mm=plate.source_arrival_snapshot.get("pick_command", {}).get(
                "platform_scan_thickness_mm", plate.source_params.get("reel_thickness")
            ),
        )
        operation = (
            "outbound.bin.material.decide@v1"
            if plate.bin_work_id
            else "outbound.rackslot.material.decide@v1"
        )
        rounds = await self._material_rounds(session, plate)
        revision = plate.source_arrival_snapshot["pick_command"].get("platform_scan_revision", 1)
        if rounds and revision > 1:
            latest = rounds[-1]
            requested = latest.request_data or {}
            if (
                latest.task_id == task.task_id
                and latest.operation == operation
                and all(
                    requested.get(key) == value
                    for key, value in context.items()
                    if key != "thickness_mm"
                )
                and requested.get("thickness_mm") is not None
                and requested.get("thickness_mm") != context["thickness_mm"]
            ):
                context["thickness_mm"] = requested["thickness_mm"]
                snapshot = {**plate.source_arrival_snapshot}
                snapshot["pick_command"] = {
                    **snapshot["pick_command"],
                    "platform_scan_thickness_mm": requested["thickness_mm"],
                }
                plate.source_arrival_snapshot = snapshot
        current = rounds[-1] if rounds else None
        if current is not None and timing is not None:
            timing["message_id"] = current.message_id
            timing["operation_id"] = current.operation_id
        previous = None
        for index, item in enumerate(rounds):
            if (
                item.task_id != task.task_id
                or item.round_no != index + 1
                or item.previous_round_id != (previous.id if previous else None)
                or item.request_data != context
                or item.operation != operation
            ):
                return plate
            if previous:
                original = await read_decision(self.requests, session, previous)
                wait = (previous.response_snapshot or {}).get("data", {})
                if (
                    original is None
                    or original.response_data != wait
                    or wait.get("result") != "WAIT"
                    or previous.unresolved
                    or previous.consumed_at_ms is None
                ):
                    return plate
                try:
                    validate_material_decision(
                        "bin" if plate.bin_work_id else "rack",
                        wait,
                        original_put=plate.put_command_code is not None,
                    )
                except (ValueError, TypeError):
                    return plate
                if previous.next_eligible_at_ms != previous.consumed_at_ms + wait["retry_after_ms"]:
                    return plate
            previous = item
        result = await read_decision(self.requests, session, current) if current else None
        data = result.response_data if result else None
        # A delivered REJECT keeps authority over NG even with a later scan on record.
        if correcting and (data is None or data.get("result") != "REJECT"):
            await self._apply_platform_scan_correction(session, plate, pending_scan, context)
            if plate.decision_attempt_count == 1:
                await self._continue_normal(
                    session, task, plate, now_ms, enabled=enabled, bindings=bindings
                )
            return plate
        retry = False
        if current:
            if result is None or data is None:
                return plate
            try:
                validate_material_decision(
                    "bin" if plate.bin_work_id else "rack",
                    data,
                    original_put=plate.put_command_code is not None,
                )
            except (ValueError, TypeError):
                return plate
            snapshot = dict(
                http_status=200, code="DECIDED", timestamp=result.response_timestamp, data=data
            )
            if not current.unresolved and current.response_snapshot != snapshot:
                return plate
            if data["result"] == "WAIT":
                if current.unresolved:
                    current.response_snapshot = snapshot
                    current.response_recorded_at_ms = current.consumed_at_ms = (
                        current.wait_recorded_at_ms
                    ) = now_ms
                    current.retry_after_ms = data["retry_after_ms"]
                    current.next_eligible_at_ms = now_ms + current.retry_after_ms
                    current.unresolved = False
                    material_state.decision_received(plate, current)
                    return plate
                if (
                    current.next_eligible_at_ms != current.consumed_at_ms + data["retry_after_ms"]
                    or now_ms < current.next_eligible_at_ms
                    or plate.final_decision_round_id is not None
                ):
                    return plate
                retry = True
        if current is None or retry:
            if no_read:
                return plate
            identity = intent_id(
                session,
                "outbound.decide",
                plate.id,
                context,
                current.operation_id if current else None,
            )
            model = BinDecide if plate.bin_work_id else RackDecide
            ref = await self.requests.send(session, model(**context), operation_id=identity)
            decision = AutoOutboundDecisionRound(
                flow_kind=plate.flow_kind,
                task_id=task.task_id,
                plate_id=plate.id,
                purpose="MATERIAL_DECIDE",
                stage_key=self._material_stage(plate),
                round_no=current.round_no + 1 if current else 1,
                previous_round_id=current.id if current else None,
                operation=operation,
                operation_id=identity,
                message_id=ref.message_id,
                request_data=context,
                unresolved=True,
            )
            session.add(decision)
            await session.flush()
            material_state.decision_requested(plate, decision)
            if plate.decision_attempt_count == 1:
                await self._continue_normal(
                    session, task, plate, now_ms, enabled=enabled, bindings=bindings
                )
            await session.flush()
            return plate
        if plate.final_decision_round_id not in (None, current.id):
            return plate
        is_ng = data["result"] == "REJECT"
        target = data["ng_locator" if is_ng else "target_locator"]
        if current.unresolved:
            current.response_snapshot = snapshot
            current.response_recorded_at_ms = current.consumed_at_ms = now_ms
            current.unresolved = False
            plate.final_decision_round_id = current.id
            material_state.decision_received(plate, current)
            plate.target_snapshot = target
            if plate.bin_work_id and plate.source_disposition == "CLOSE":
                await self._stop_unpicked_prefetch(session, plate, now_ms)

        if plate.target_snapshot != target:
            return plate
        if plate.put_command_code is None:
            role_name = "BIN_ARM" if is_ng else "RACK_ARM"
            role = next((b for b in bindings.values() if b and b.device_role == role_name), None)
            if (
                not enabled
                or role is None
                or not await self.platform_clear(session, plate)
                or (not is_ng and not await self._target_ready(session, task, plate, bindings))
            ):
                return plate
            if is_ng:
                params = dict(source=SCAN, target=NG)
                timeout_ms = 0
            else:
                params = dict(
                    source=SCAN,
                    target=dict(
                        location_id="STATION_A",
                        location_type="FIVE_LAYER_RACK",
                        **{k: target[k] for k in ("rack_id", "rack_face")},
                        rack_layer=str(target["rack_layer"]),
                        rack_column=str(target["rack_column"]),
                        reel_thickness=plate.source_params["reel_thickness"],
                        reel_diameter=size_inch_value(plate.source_params),
                    ),
                )
                timeout_ms = 0
            plate.put_call_key = f"auto:{task.task_id}:outbound:{plate.id}:put"
            command = PickAndPut(**params)
            params = command.model_dump()
            view = await self.ecs.create(
                session,
                owner=OWNER,
                call_key=plate.put_call_key,
                device_code=role.device_code,
                timeout_ms=timeout_ms,
                command=command,
            )
            material_state.command_created(plate, "put", view.command_code)
            # Keep the exact target locator available to the public rack authority reader.
            plate.source_arrival_snapshot = {
                **plate.source_arrival_snapshot,
                "put_command": dict(
                    device_code=role.device_code,
                    timeout_ms=timeout_ms,
                    params=params,
                ),
            }
        await observe_arm_result(self.ecs, session, plate, "put", owner=OWNER)
        put = await self._result(session, plate, "put")
        if put is None:
            return plate
        material_state.put_succeeded(plate, put, now_ms)
        if plate.report_message_id is None:
            report = dict(
                task_id=task.task_id,
                source_locator=plate.source_locator,
                barcode=scan.barcode,
                to_locator={k: target[k] for k in ("type", "zone_code")}
                if is_ng
                else {k: target[k] for k in ("type", "rack_id", "rack_face", "slot_id")},
                occurred_at=put.finish_time,
            )
            plate.report_operation_id = intent_id(session, "outbound.report", plate.id, report)
            ref = await self.requests.send(
                session, MovementReport(**report), operation_id=plate.report_operation_id
            )
            plate.report_sent_at_ms = now_ms
            plate.report_message_id, plate.report_data = ref.message_id, report
        if is_ng and enabled:
            round_ = await self._continue_exception(
                session, task, plate, now_ms, source_done=False, bindings=bindings
            )
            if round_ is not None:
                plate.pending = prior_pending
        await session.flush()
        return plate

    @staticmethod
    def _arrival_context(plate):
        return {
            k: v
            for k, v in plate.source_arrival_snapshot.items()
            if k not in ("pick_command", "put_command", "pending_platform_scan")
        }

    async def _empty_context(self, session, plate, result):
        if plate.barcode is not None:
            # A scan for this pick conflicts with an empty observation.
            return None
        context = dict(
            task_id=plate.task_id,
            source_locator=plate.source_locator,
            observed_at=result.finish_time,
        )
        if plate.source_member_id is not None:
            member = await session.get(AutoOutboundSourceMember, plate.source_member_id)
            if (
                member is None
                or member.task_id != plate.task_id
                or member.preparation_action_id != plate.source_preparation_action_id
            ):
                return None
            context["plan_revision"] = member.plan_revision
        return context

    async def _empty_rounds(self, session, plate, context):
        rounds = list(
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(
                    AutoOutboundDecisionRound.plate_id == plate.id,
                    AutoOutboundDecisionRound.purpose == "EMPTY_DECIDE",
                )
                .order_by(AutoOutboundDecisionRound.round_no)
            )
        )
        previous = None
        for index, round_ in enumerate(rounds, 1):
            if (
                round_.task_id != plate.task_id
                or round_.operation != EMPTY
                or round_.stage_key != f"plate:{plate.id}:empty"
                or round_.request_data != context
                or round_.round_no != index
                or round_.previous_round_id != (previous.id if previous else None)
            ):
                return None
            if previous and not await self._recorded_wait(session, previous):
                return None
            previous = round_
        return rounds

    async def _recorded_wait(self, session, round_):
        response = await read_decision(self.requests, session, round_)
        snapshot = round_.response_snapshot or {}
        data = snapshot.get("data", {})
        if (
            round_.unresolved
            or round_.consumed_at_ms is None
            or round_.wait_recorded_at_ms != round_.consumed_at_ms
            or response is None
            or snapshot.get("timestamp") != response.response_timestamp
        ):
            return False
        if recorded_bin_recheck(round_, response):
            return True
        try:
            wait = Wait.model_validate(response.response_data)
        except (ValueError, TypeError):
            return False
        return (
            data == (wait.model_dump() if round_.purpose == "WORK_PLAN" else response.response_data)
            and round_.retry_after_ms == wait.retry_after_ms
            and round_.next_eligible_at_ms == round_.consumed_at_ms + wait.retry_after_ms
        )

    async def _empty_closed(self, session, plate):
        if plate.empty_observation is None or plate.final_decision_round_id is None:
            return None
        result = await self._result(session, plate, "pick", empty=True)
        context = await self._empty_context(session, plate, result) if result else None
        if context is None or context != plate.empty_observation:
            return None
        rounds = await self._empty_rounds(session, plate, context)
        if not rounds:
            return None
        round_ = rounds[-1]
        if (
            round_.unresolved
            or round_.consumed_at_ms is None
            or round_.id != plate.final_decision_round_id
            or plate.physical_closure_basis
            not in (
                self._empty_basis(plate, round_),
                {
                    "kind": "PICK_EMPTY_NG",
                    "command_code": plate.pick_command_code,
                },
            )
        ):
            return None
        response = await read_decision(self.requests, session, round_)
        data = (round_.response_snapshot or {}).get("data")
        if response is None or response.response_data != data:
            return None
        try:
            decision = EMPTY_DECISION.validate_python(data)
        except (TypeError, ValueError):
            return None
        if decision.result == "RETRY":
            return "RETRY"
        if decision.result == "SOURCE_DONE" and plate.source_closed_basis == {
            "kind": "SOURCE_DONE",
            "round_id": round_.id,
        }:
            return "SOURCE_DONE"
        return None

    @staticmethod
    def _empty_basis(plate, round_):
        return dict(kind="EMPTY", command_code=plate.pick_command_code, round_id=round_.id)

    async def _empty(self, session, task, plate, result, now_ms, *, allow_continue, bindings):
        from .request.outbound_source_empty_decide_v1 import EmptyDecide

        context = await self._empty_context(session, plate, result)
        if context is None or plate.empty_observation not in (None, context):
            return
        rounds = await self._empty_rounds(session, plate, context)
        if rounds is None:
            return
        plate.empty_observation = context
        plate.execution_state = "FAILED"
        plate.pick_state = "FAILED"
        plate.physical_failure_code = "PICK_EMPTY"
        plate.pick_consumed_at_ms = plate.pick_consumed_at_ms or now_ms
        round_ = rounds[-1] if rounds else None
        pick_empty_ng = (
            plate.bin_work_id is not None and result.data.get("pick_and_put_result") == "PICK_EMPTY"
        )
        if pick_empty_ng and round_ is None:
            operation_id = intent_id(session, "outbound.empty", plate.id, context)
            ref = await self.requests.send(
                session, EmptyDecide.model_validate(context), operation_id=operation_id
            )
            round_ = AutoOutboundDecisionRound(
                task_id=plate.task_id,
                purpose="EMPTY_DECIDE",
                plate_id=plate.id,
                stage_key=f"plate:{plate.id}:empty",
                round_no=1,
                operation=EMPTY,
                operation_id=operation_id,
                message_id=ref.message_id,
                request_data=context,
                unresolved=True,
            )
            session.add(round_)
            await session.flush()
            plate.physical_closure_basis = {
                "kind": "PICK_EMPTY_NG",
                "command_code": plate.pick_command_code,
            }
            plate.pending = True
            work = await session.get(AutoBinWork, plate.bin_work_id)
            if work is not None:
                work.terminal_basis = {
                    "kind": "PICK_EMPTY_NG",
                    "bin_route": "NG",
                    "plate_id": plate.id,
                    "round_id": round_.id,
                }
                work.terminal_at_ms = now_ms
            await session.flush()
            return
        if round_ is not None:
            if not round_.unresolved:
                if await self._empty_closed(session, plate) == "SOURCE_DONE":
                    if allow_continue and await self._continue_exception(
                        session, task, plate, now_ms, source_done=True, bindings=bindings
                    ):
                        plate.pending = False
                    return
                if (
                    not await self._recorded_wait(session, round_)
                    or now_ms < round_.next_eligible_at_ms
                ):
                    return
            else:
                response = await read_decision(self.requests, session, round_)
                if response is None:
                    return
                data = response.response_data
                try:
                    decision = EMPTY_DECISION.validate_python(data)
                except (ValueError, TypeError):
                    return
                round_.response_snapshot = dict(
                    http_status=200,
                    code="DECIDED",
                    timestamp=response.response_timestamp,
                    data=data,
                )
                round_.response_recorded_at_ms = round_.consumed_at_ms = now_ms
                round_.unresolved = False
                if decision.result == "WAIT":
                    round_.wait_recorded_at_ms = now_ms
                    round_.retry_after_ms = decision.retry_after_ms
                    round_.next_eligible_at_ms = now_ms + decision.retry_after_ms
                else:
                    plate.final_decision_round_id = round_.id
                    if not pick_empty_ng or decision.result == "RETRY":
                        plate.physical_closure_basis = self._empty_basis(plate, round_)
                    material_state.complete(plate, now_ms)
                    if decision.result == "RETRY":
                        if pick_empty_ng:
                            work = await session.get(AutoBinWork, plate.bin_work_id)
                            if (work.terminal_basis or {}).get("kind") == "PICK_EMPTY_NG" and (
                                work.terminal_basis.get("plate_id") == plate.id
                            ):
                                work.terminal_basis = work.terminal_at_ms = None
                        session.add(
                            AutoOutboundPlate(
                                task_id=plate.task_id,
                                bin_work_id=plate.bin_work_id,
                                source_member_id=plate.source_member_id,
                                source_rack_job_id=plate.source_rack_job_id,
                                source_preparation_action_id=plate.source_preparation_action_id,
                                **material_state.grant_fields(task, round_, plate.plan_revision),
                                grant_kind="EMPTY_RETRY",
                                grant_round_id=round_.id,
                                grant_snapshot=data,
                                source_locator=plate.source_locator,
                                source_params=plate.source_params,
                                source_arrival_snapshot=self._arrival_context(plate),
                                pick_call_key=f"auto:{plate.task_id}:outbound:retry:{round_.id}",
                                pending=True,
                            )
                        )
                        plate.pending = False
                    else:
                        plate.source_closed_basis = dict(kind="SOURCE_DONE", round_id=round_.id)
                        if pick_empty_ng or (
                            allow_continue
                            and await self._continue_exception(
                                session, task, plate, now_ms, source_done=True, bindings=bindings
                            )
                        ):
                            plate.pending = False
                await session.flush()
                return
        operation_id = intent_id(
            session, "outbound.empty", plate.id, context, round_.operation_id if round_ else None
        )
        ref = await self.requests.send(
            session, EmptyDecide.model_validate(context), operation_id=operation_id
        )
        session.add(
            AutoOutboundDecisionRound(
                task_id=plate.task_id,
                purpose="EMPTY_DECIDE",
                plate_id=plate.id,
                stage_key=f"plate:{plate.id}:empty",
                round_no=len(rounds) + 1,
                previous_round_id=round_.id if round_ else None,
                operation=EMPTY,
                operation_id=operation_id,
                message_id=ref.message_id,
                request_data=context,
                unresolved=True,
            )
        )
        await session.flush()

    async def _stop_unpicked_prefetch(self, session, plate, now_ms):
        # READY can arrive before the preceding decision. Never discard an
        # already registered PICK, even when it references the same cell.
        grant = await self._exception_round(session, plate)
        if not grant or not grant.normal_continuation or grant.unresolved:
            return
        child = await session.scalar(
            select(AutoOutboundPlate).where(
                AutoOutboundPlate.task_id == plate.task_id,
                AutoOutboundPlate.bin_work_id == plate.bin_work_id,
                AutoOutboundPlate.grant_round_id == grant.id,
                AutoOutboundPlate.pick_command_code.is_(None),
                AutoOutboundPlate.parent_cancelled_at_ms.is_(None),
            )
        )
        if child and child.source_locator == plate.source_locator:
            # The current plate lock does not cover the prefetched plate or its grant.
            # Acquire both before any mutation can autoflush under the workline lock.
            await session.refresh(child, with_for_update={"nowait": True})
            await session.refresh(grant, with_for_update={"nowait": True})
            if (
                child.pick_command_code is not None
                or child.parent_cancelled_at_ms is not None
                or child.grant_round_id != grant.id
                or child.source_locator != plate.source_locator
                or not grant.normal_continuation
                or grant.unresolved
            ):
                return
            grant.error_code = "SOURCE_CLOSED"
            child.parent_cancelled_at_ms = now_ms
            child.parent_cancel_basis = {
                "kind": "SOURCE_CLOSED",
                "round_id": plate.final_decision_round_id,
            }
            material_state.finish_cancel(child, now_ms)

    async def _exception_round(self, session, plate):
        model = AutoOutboundDecisionRound
        latest = await session.scalar(
            select(model)
            .where(
                model.task_id == plate.task_id,
                model.purpose == "WORK_PLAN",
                model.bin_work_id == plate.bin_work_id,
                model.source_preparation_action_id == plate.source_preparation_action_id,
                model.trigger_plate_id == plate.id,
            )
            .order_by(model.round_no.desc())
            .limit(1)
        )
        # WAIT retries share their trigger. An earlier WAIT cannot stand in
        # for the READY which was invalidated by CLOSE.
        return latest if latest and latest.error_code != "SOURCE_CLOSED" else None

    async def _continue_exception(self, session, task, plate, now_ms, *, source_done, bindings):
        if source_done and await self._empty_closed(session, plate) != "SOURCE_DONE":
            return None
        if not source_done and not await self.closed(session, plate):
            return None
        existing = await self._exception_round(session, plate)
        if existing is not None:
            if (
                plate.bin_work_id is not None
                and (existing.unresolved or existing.next_eligible_at_ms is not None)
                and existing.normal_continuation
                and plate.source_disposition == "CLOSE"
            ):
                return None
            return existing
        if task.status != "EXECUTING" and not (
            task.status == "CANCELLED" and plate.bin_work_id is not None
        ):
            return None
        if not await self._source_ready(session, task, plate, bindings):
            return None
        others = [
            p
            for p in await self._subject_plates(
                session, bin_work_id=plate.bin_work_id, member_id=plate.source_member_id
            )
            if p.id != plate.id and not material_state.cancelled_and_drained(p)
        ]
        for other in others:
            if await self._decision(session, other) is None and not await self.closed(
                session, other
            ):
                return None
        common = dict(
            work_line_id=task.work_line_id,
            now_ms=now_ms,
            trigger_plate_id=plate.id,
            locked_bindings=bindings,
        )
        if plate.bin_work_id is not None:
            work = await session.get(AutoBinWork, plate.bin_work_id)
            round_ = await self.work_plans.start_bin(session, arrival_id=work.arrival_id, **common)
        else:
            round_ = await self.work_plans.start_return_face(
                session, member_id=plate.source_member_id, **common
            )
        return round_ if round_ is not None and round_.trigger_plate_id == plate.id else None

    async def _continue_normal(self, session, task, plate, now_ms, *, enabled, bindings):
        common = dict(work_line_id=task.work_line_id, now_ms=now_ms, locked_bindings=bindings)
        plan = None
        if plate.bin_work_id is not None:
            work = await session.get(AutoBinWork, plate.bin_work_id)
            if work is not None and task.status == "EXECUTING":
                work.normal_plan_due = True
                if enabled:
                    plan = await self.work_plans.start_bin(
                        session, arrival_id=work.arrival_id, **common
                    )
        else:
            member = await session.get(AutoOutboundSourceMember, plate.source_member_id)
            if member is not None and task.status == "EXECUTING":
                member.normal_plan_due = True
                if enabled:
                    plan = await self.work_plans.start_return_face(
                        session, member_id=member.id, **common
                    )
        if plan is not None and plan.normal_continuation and plan.trigger_plate_id is None:
            plan.trigger_plate_id = plate.id

    async def _final_material(self, session, plate):
        if plate.put_command_code is None and plate.source_arrival_snapshot.get(
            "pending_platform_scan"
        ):
            return None
        if plate.final_decision_round_id is None or not await self._grant(session, plate):
            return None
        round_ = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
        if (
            round_ is None
            or round_.task_id != plate.task_id
            or round_.plate_id != plate.id
            or round_.purpose != "MATERIAL_DECIDE"
            or round_.operation
            != (
                "outbound.bin.material.decide@v1"
                if plate.bin_work_id
                else "outbound.rackslot.material.decide@v1"
            )
            or round_.consumed_at_ms is None
            or round_.unresolved
        ):
            return None
        response = await read_decision(self.requests, session, round_)
        data = response.response_data if response else None
        if (
            not isinstance(data, dict)
            or data != (round_.response_snapshot or {}).get("data")
            or data.get("result") not in ("ACCEPT", "REJECT")
            or data.get("ng_locator" if data["result"] == "REJECT" else "target_locator")
            != plate.target_snapshot
        ):
            return None
        try:
            validate_material_decision(
                "bin" if plate.bin_work_id else "rack",
                data,
                original_put=plate.put_command_code is not None,
            )
        except (ValueError, TypeError):
            return None
        scan = await self._pick_scan(session, plate)
        if scan is None:
            return None
        expected = {k: v for k, v in plate.source_locator.items() if k != "type"}
        expected.update(
            task_id=plate.task_id,
            barcode=scan.barcode,
            scanned_at=scan.scanned_at,
            thickness_mm=plate.source_arrival_snapshot.get("pick_command", {}).get(
                "platform_scan_thickness_mm", plate.source_params.get("reel_thickness")
            ),
        )
        if round_.request_data != expected:
            return None
        chain = await self._material_rounds(session, plate)
        previous = None
        for index, item in enumerate(chain):
            if (
                item.round_no != index + 1
                or item.task_id != plate.task_id
                or item.request_data != expected
                or item.operation != round_.operation
                or item.previous_round_id != (previous.id if previous else None)
            ):
                return None
            if previous:
                response = await read_decision(self.requests, session, previous)
                wait = (previous.response_snapshot or {}).get("data", {})
                if (
                    previous.unresolved
                    or previous.consumed_at_ms is None
                    or response is None
                    or response.response_data != wait
                    or wait.get("result") != "WAIT"
                ):
                    return None
                try:
                    validate_material_decision(
                        "bin" if plate.bin_work_id else "rack",
                        wait,
                        original_put=plate.put_command_code is not None,
                    )
                except (ValueError, TypeError):
                    return None
                if previous.next_eligible_at_ms != previous.consumed_at_ms + wait["retry_after_ms"]:
                    return None
            previous = item
        if not chain or chain[-1].id != round_.id:
            return None
        return data, scan

    async def _decision(self, session, plate):
        decision = await self._final_material(session, plate)
        return decision if decision and decision[0]["result"] == "ACCEPT" else None

    async def _expected_report(self, session, plate):
        decision = await self._final_material(session, plate)
        put = await self._result(session, plate, "put")
        if decision is None or put is None:
            return None
        data, scan = decision
        command = plate.source_arrival_snapshot.get("put_command", {}).get("params", {})
        if data["result"] == "REJECT":
            if command != dict(source=SCAN, target=NG):
                return None
            return dict(
                task_id=plate.task_id,
                source_locator=plate.source_locator,
                barcode=scan.barcode,
                to_locator={k: data["ng_locator"][k] for k in ("type", "zone_code")},
                occurred_at=put.finish_time,
            )
        target = data["target_locator"]
        job = (
            await self.dispatch.progress(session, job_id=plate.target_rack_job_id)
            if plate.target_rack_job_id
            else None
        )
        action = (
            next((a for a in job.actions if a.id == plate.target_preparation_action_id), None)
            if job
            else None
        )
        point = {"kind": "RACK_POSITION", "location_code": job.origin.point} if job else None
        if (
            job is None
            or job.origin.task_id != plate.task_id
            or job.origin.rack_id != target["rack_id"]
            or action is None
            or action.kind not in ("ENTER", "ROTATE")
            or action.phase != "APPLIED"
            or not action.outcome
            or action.outcome.get("status") != "SUCCEEDED"
            or action.actual_position != point
            or action.actual_face != target["rack_face"]
            or action.target_face != target["rack_face"]
        ):
            return None
        expected = dict(
            source=SCAN,
            target=dict(
                location_id="STATION_A",
                location_type="FIVE_LAYER_RACK",
                **{k: target[k] for k in ("rack_id", "rack_face")},
                rack_layer=str(target["rack_layer"]),
                rack_column=str(target["rack_column"]),
                reel_thickness=plate.source_params["reel_thickness"],
                reel_diameter=size_inch_value(plate.source_params),
            ),
        )
        try:
            normalized = PickAndPut(**expected).model_dump()
            legacy_expected = PickAndPut(
                **{
                    **expected,
                    "target": {
                        **expected["target"],
                        "reel_diameter": plate.source_params["reel_diameter"],
                    },
                }
            ).model_dump()
        except ValidationError:
            return None
        if command not in (expected, normalized, legacy_expected):
            return None
        return dict(
            task_id=plate.task_id,
            source_locator=plate.source_locator,
            barcode=scan.barcode,
            to_locator={k: target[k] for k in ("type", "rack_id", "rack_face", "slot_id")},
            occurred_at=put.finish_time,
        )

    async def _normal_report(self, session, plate, *, consuming=False):
        expected = await self._expected_report(session, plate)
        if expected is None or plate.report_message_id is None or plate.report_data != expected:
            return None
        return await read_movement_report(
            self.requests, session, plate, REPORT, consuming=consuming
        )

    async def closed(self, session, plate):
        task = await session.get(AutoTask, plate.task_id)
        if (plate.physical_closure_basis or {}).get("kind") == "MANUAL_NG_OVERRIDE":
            work = await session.get(AutoBinWork, plate.bin_work_id)
            return bool(work and self._manual_plate(work, plate))
        if (plate.physical_closure_basis or {}).get("kind") == "PICK_EMPTY_NG":
            return (
                plate.bin_work_id is not None
                and plate.empty_observation is not None
                and plate.pick_consumed_at_ms is not None
                and plate.put_command_code is None
                and not plate.pending
                and await self._empty_closed(session, plate) == "SOURCE_DONE"
            )
        if (
            task is not None
            and task.status == "CANCELLED"
            and plate.physical_closure_basis == {"kind": "TASK_CANCELLED"}
        ):
            return True
        if plate.empty_observation is not None:
            return (
                await self._grant(session, plate)
                and await self._empty_closed(session, plate) is not None
            )
        if plate.direct_obligations_closed_at_ms is not None and plate.physical_closure_basis == {
            "kind": "MANUAL_NG",
            "command_code": plate.put_command_code,
            "round_id": plate.final_decision_round_id,
        }:
            expected = await self._expected_report(session, plate)
            if (
                expected is None
                or expected != plate.report_data
                or expected["to_locator"]["type"] != "NG_ZONE"
                or plate.report_message_id is None
            ):
                return False
            decision = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
            if decision.response_snapshot["data"]["source_disposition"] == "CLOSE" and (
                plate.source_closed_basis != {"kind": "NG_CLOSE", "round_id": decision.id}
            ):
                return False
            report = await self.requests.get_result(
                session,
                message_id=plate.report_message_id,
                operation=REPORT,
                operation_id=plate.report_operation_id,
            )
            return report.availability == "FOUND" and report.delivery_status == "ABANDONED"
        if plate.report_consumed_at_ms is None or plate.report_response is None:
            return False
        report = await self._normal_report(session, plate)
        return report is not None and plate.report_response == dict(
            http_status=200, code=report.response_code, timestamp=report.response_timestamp, data={}
        )

    async def advance_report(self, session, *, plate_id, now_ms):
        plate = await session.get(
            AutoOutboundPlate, plate_id, with_for_update={"nowait": True}, populate_existing=True
        )
        if plate is None or plate.report_consumed_at_ms is not None:
            return plate
        report = await self._normal_report(session, plate, consuming=True)
        if report is None:
            return plate
        material_state.record_report(plate, report, now_ms)
        if (
            plate.parent_cancelled_at_ms is not None
            or plate.report_data["to_locator"]["type"] != "NG_ZONE"
        ):
            plate.pending = (plate.platform_scan_revision or 1) > 1 and await drain_decisions(
                session, self, plate, now_ms, superseded_only=True
            )
        else:
            final = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
            if final.response_snapshot["data"]["source_disposition"] == "CLOSE":
                plate.source_closed_basis = dict(kind="NG_CLOSE", round_id=final.id)
        return plate

    @staticmethod
    def _manual_plate(work, plate):
        basis = work.terminal_basis or {}
        reports = basis.get("reports") or []
        return (
            basis.get("kind") == "MANUAL_NG_OVERRIDE"
            and basis.get("bin_route") == "NG"
            and work.business_type == "outbound"
            and plate.task_id == work.task_id
            and plate.bin_work_id == work.id
            and plate.source_locator.get("bin_code") == work.bin_code
            and not plate.pending
            and plate.put_consumed_at_ms is not None
            and work.terminal_at_ms is not None
            and plate.direct_obligations_closed_at_ms == work.terminal_at_ms == basis.get("at_ms")
            and plate.physical_closure_basis == {k: v for k, v in basis.items() if k != "bin_route"}
            and len(reports) == 1
            and reports[0].get("plate_id") == plate.id
            and reports[0].get("operation_id") == plate.report_operation_id
            and reports[0].get("response_code") == "REJECTED"
            and (plate.report_data or {}).get("to_locator", {}).get("type") == "NG_ZONE"
        )

    async def force_ng_and_resume(self, session, *, work, operator, reason, now_ms):
        existing = work.terminal_basis or {}
        replay = existing.get("kind") == "MANUAL_NG_OVERRIDE"
        if not replay and (
            work.terminal_basis is not None
            or not work.pending
            or work.release_command_code
            or work.release_consumed_at_ms is not None
            or work.production_hold_reason
            or work.normal_plan_due
            or not await arrival_is_open(self.roller, session, work)
        ):
            raise ValueError("料箱已释放或当前不可恢复")
        plates = await self._subject_plates(session, bin_work_id=work.id)
        pending = []
        for plate in plates:
            if plate.task_id != work.task_id:
                raise ValueError("料盘任务不匹配")
            if self._manual_plate(work, plate) or not await self.closed(session, plate):
                pending.append(plate)
        if len(pending) != 1 or (replay and not self._manual_plate(work, pending[0])):
            raise ValueError("必须有且仅有一盘待处理的 NG 报告")
        plate = pending[0]
        current_material_unresolved = await session.scalar(
            select(AutoOutboundDecisionRound.id)
            .where(
                AutoOutboundDecisionRound.task_id == work.task_id,
                AutoOutboundDecisionRound.plate_id.in_([subject.id for subject in plates]),
                AutoOutboundDecisionRound.unresolved,
            )
            .limit(1)
        )
        expected = await self._expected_report(session, plate)
        if (
            not expected
            or expected != plate.report_data
            or expected["to_locator"]["type"] != "NG_ZONE"
            or not plate.report_message_id
            or not plate.report_operation_id
            or plate.put_consumed_at_ms is None
            or plate.report_consumed_at_ms is not None
            or (
                not replay
                and (not plate.pending or plate.direct_obligations_closed_at_ms is not None)
            )
            or current_material_unresolved is not None
        ):
            raise ValueError("缺少原始投 NG 成功证据或存在未完成计划")
        if not replay:
            plan = await self.work_plans.consume_bin(
                session,
                work_line_id=work.work_line_id,
                arrival_id=work.arrival_id,
                task_id=work.task_id,
                now_ms=now_ms,
                drain_only=True,
            )
            if plan is None or plan.unresolved:
                raise ValueError("存在未完成计划")
        report = await self.requests.stop_rejected_fact(
            session,
            message_id=plate.report_message_id,
            operation=REPORT,
            operation_id=plate.report_operation_id,
            data=expected,
        )
        if not report:
            raise ValueError("未确认 WMS 拒绝或报告仍在发送")
        if not replay:
            evidence = dict(
                kind="MANUAL_NG_OVERRIDE",
                operator=str(operator),
                reason=reason,
                at_ms=now_ms,
                reports=[dict(plate_id=plate.id, **report)],
            )
            work.terminal_basis = dict(bin_route="NG", **evidence)
            work.terminal_at_ms = now_ms
            plate.physical_closure_basis = evidence
            plate.direct_obligations_closed_at_ms = now_ms
            plate.pending = False
            await session.flush()
        return dict(
            task_id=work.task_id,
            bin_work_id=work.id,
            bin_code=work.bin_code,
            cell_id=plate.source_locator["cell_id"],
            plate_id=plate.id,
            idempotent=replay,
            report=report,
        )

    async def _subject_plates(self, session, *, bin_work_id=None, member_id=None):
        query = (
            select(AutoOutboundPlate).where(AutoOutboundPlate.bin_work_id == bin_work_id)
            if bin_work_id
            else select(AutoOutboundPlate).where(AutoOutboundPlate.source_member_id == member_id)
        )
        return list(await session.scalars(query))

    async def _subject_closed(
        self, session, *, bin_work_id=None, member_id=None, reports=True, for_release=False
    ):
        plates = await self._subject_plates(session, bin_work_id=bin_work_id, member_id=member_id)
        subject = (
            await session.get(AutoBinWork, bin_work_id)
            if bin_work_id is not None
            else await session.get(AutoOutboundSourceMember, member_id)
        )
        if subject is None or subject.normal_plan_due:
            return False
        if bin_work_id and (subject.terminal_basis or {}).get("kind") == "MANUAL_NG_OVERRIDE":
            return sum(self._manual_plate(subject, p) for p in plates) == 1 and all(
                [p.task_id == subject.task_id and await self.closed(session, p) for p in plates]
            )
        terminal = await self._subject_no_work(session, subject)
        if terminal is None:
            return False
        accepted = []
        for plate in plates:
            if plate.task_id != subject.task_id:
                return False
            if material_state.cancelled_and_drained(plate):
                continue
            decision = await self._decision(session, plate)
            if decision is not None:
                accepted.append(plate)
                continue
            if not await self.closed(session, plate):
                return False
            if await self._empty_closed(session, plate) == "RETRY":
                if not any(p.grant_round_id == plate.final_decision_round_id for p in plates):
                    return False
            elif await self._exception_round(session, plate) is None:
                return False
        # Only a normal tail round allows SCAN2 release ahead of the original reports.
        if reports and not (for_release and terminal.normal_continuation):
            for plate in accepted:
                if not await self.closed(session, plate):
                    return False
        return True

    async def bin_closed(self, session, work, *, for_release=False):
        return work.business_type == "outbound" and await self._subject_closed(
            session, bin_work_id=work.id, for_release=for_release
        )

    async def face_closed(self, session, member):
        return await self._subject_closed(session, member_id=member.id)

    async def face_source_terminal(self, session, member):
        return await self._subject_closed(session, member_id=member.id, reports=False)

    async def _subject_no_work(self, session, subject):
        basis = subject.terminal_basis or {}
        if basis.get("kind") != "NO_WORK":
            return None
        round_ = await session.get(AutoOutboundDecisionRound, basis.get("round_id"))
        is_bin = isinstance(subject, AutoBinWork)
        operation = "outbound.bin.work_plan@v1" if is_bin else "outbound.return_rack.work_plan@v1"
        request = (
            dict(task_id=subject.task_id, bin_code=subject.bin_code, scanned_at=subject.scanned_at)
            if is_bin
            else dict(
                task_id=subject.task_id,
                rack_id=subject.rack_id,
                rack_face=subject.rack_face,
                arrived_at=subject.arrived_at_ms,
            )
        )
        if (
            round_ is None
            or round_.task_id != subject.task_id
            or round_.purpose != "WORK_PLAN"
            or round_.bin_work_id != (subject.id if is_bin else None)
            or round_.source_preparation_action_id
            != (None if is_bin else subject.preparation_action_id)
            or round_.unresolved
            or round_.consumed_at_ms is None
            or round_.operation != operation
            or round_.operation_id != basis.get("operation_id")
            or round_.request_data != request
        ):
            return None
        response = await read_decision(self.requests, session, round_)
        normalized = None
        if response:
            try:
                normalized = (
                    PLANS["bin" if is_bin else "rack"]
                    .validate_python(response.response_data)
                    .model_dump(exclude_defaults=True)
                )
            except (ValueError, TypeError):
                normalized = None
        if (
            response
            and normalized is not None
            and normalized["result"] == "NO_WORK"
            and round_.response_snapshot
            == dict(
                http_status=200,
                code="DECIDED",
                timestamp=response.response_timestamp,
                data=normalized,
            )
        ):
            return round_
        return None

    async def source_clear(self, session, *, job_id):
        plates = list(
            await session.scalars(
                select(AutoOutboundPlate).where(AutoOutboundPlate.source_rack_job_id == job_id)
            )
        )
        for plate in plates:
            if material_state.cancelled_and_drained(plate):
                continue
            if await self._pick_scan(session, plate) is None and not (
                plate.empty_observation is not None and await self.closed(session, plate)
            ):
                return False
        return True

    async def target_clear(self, session, *, job_id):
        job = await self.dispatch.progress(session, job_id=job_id)
        if job is None:
            return False
        plates = list(
            await session.scalars(
                select(AutoOutboundPlate).where(AutoOutboundPlate.task_id == job.origin.task_id)
            )
        )
        for plate in plates:
            if material_state.cancelled_and_drained(plate):
                continue
            if plate.target_rack_job_id == job_id and plate.put_call_key is not None:
                if await self._result(session, plate, "put") is None:
                    return False
            elif (
                (plate.target_snapshot or {}).get("rack_id") == job.origin.rack_id
                and plate.final_decision_round_id is not None
                and plate.put_call_key is None
            ):
                final = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
                data = (final.response_snapshot or {}).get("data", {}) if final else {}
                if data.get("result") == "ACCEPT":
                    if (
                        data.get("target_preparation") is None
                        and job.origin.source_ref == f"PLATE_TARGET:{plate.id}"
                        and plate.target_rack_job_id == job_id
                        and plate.target_preparation_action_id is None
                        and job.position_action_id is None
                    ):
                        continue
                    own = next(
                        (
                            a
                            for a in job.actions
                            if a.id == plate.target_preparation_action_id
                            and a.source_ref == f"PLATE_TARGET:{plate.id}"
                        ),
                        None,
                    )
                    if (
                        data.get("target_preparation") not in ("ROTATE", "REPLACE")
                        or own is not None
                    ):
                        return False
        return True

    async def target_reports_closed(self, session, *, job_id):
        plates = list(
            await session.scalars(
                select(AutoOutboundPlate).where(AutoOutboundPlate.target_rack_job_id == job_id)
            )
        )
        plates = [
            plate
            for plate in plates
            if plate.report_message_id is not None
            or not material_state.cancelled_and_drained(plate)
        ]
        if any(plate.report_consumed_at_ms is None for plate in plates):
            return False
        for plate in plates:
            if not await self.closed(session, plate):
                return False
        return True

    async def _covered_supply_progress(self, session, task, supplies):
        if self.roller is None:
            return None
        progress = await self.roller.get_supply_progress(
            session, work_line_id=task.work_line_id, task_id=task.task_id
        )
        expected = {(m.plan_revision, m.rack_id, m.rack_face) for m in supplies}
        if {
            (p.source.plan_revision, p.source.rack_id, p.source.rack_face) for p in progress
        } != expected or len(progress) != len(expected):
            return None
        return progress

    async def target_demand(self, session, *, job, rows):
        """Only original, fully covered production demand may release a TRANSFER rack."""
        task = await session.get(AutoTask, job.origin.task_id)
        inputs = [r for r in rows[AutoTaskInput] if r.task_id == task.task_id]
        members = [m for m in rows[AutoOutboundSourceMember] if m.task_id == task.task_id]
        supplies = [m for m in rows[AutoSupplyMember] if m.task_id == task.task_id]
        plates = [p for p in rows[AutoOutboundPlate] if p.task_id == task.task_id]
        rounds = [r for r in rows[AutoOutboundDecisionRound] if r.task_id == task.task_id]
        bins = [b for b in rows[AutoBinWork] if b.task_id == task.task_id]
        expected_members = {
            (r.id, r.applied_plan_revision, index, rack["rack_id"], face)
            for r in inputs
            if r.applied_plan_revision is not None
            for index, rack in enumerate(r.effective_request.get("added_return_racks", []))
            for face in rack["rack_faces"]
        }
        actual_members = {
            (m.plan_input_id, m.plan_revision, m.rack_array_index, m.rack_id, m.rack_face)
            for m in members
        }
        expected_supply = {
            (
                r.id,
                r.applied_plan_revision,
                index,
                face_index,
                rack["rack_id"],
                face,
                r.operation_id,
            )
            for r in inputs
            if r.applied_plan_revision is not None
            for index, rack in enumerate(r.effective_request.get("added_bin_source_racks", []))
            for face_index, face in enumerate(rack["rack_face"])
        }
        actual_supply = {
            (
                m.plan_input_id,
                m.plan_revision,
                m.rack_array_index,
                m.face_array_index,
                m.rack_id,
                m.rack_face,
                m.supply_change_id,
            )
            for m in supplies
        }
        if (
            expected_members != actual_members
            or len(actual_members) != len(members)
            or expected_supply != actual_supply
            or len(actual_supply) != len(supplies)
        ):
            return "UNKNOWN"
        if task.status == "COMPLETED" and task.closed_at_ms is not None:
            from .task_flow import TaskFlow

            proof = await TaskFlow(
                self.requests, roller=self.roller, dispatch=self.dispatch, outbound=self
            ).retention_basis(session, task, now_ms=task.closed_at_ms)
            if proof is not None and await self.target_clear(session, job_id=job.id):
                return "NONE"
        # An executing task can release this target only for a verified REPLACE.
        # Missing coverage can yield UNKNOWN, so retain the full path in that case.
        if task.status == "EXECUTING" and not any(
            p.put_call_key is None and p.final_decision_round_id is not None for p in plates
        ):
            if (
                not supplies
                or await self._covered_supply_progress(session, task, supplies) is not None
            ):
                return "CONTINUE"
        plate_ids = {p.id for p in plates}
        plates_by_id = {plate.id: plate for plate in plates}
        current_material_round_ids = {
            round_.id
            for round_ in rounds
            if round_.purpose == "MATERIAL_DECIDE"
            and round_.plate_id in plate_ids
            and round_.stage_key == self._material_stage(plates_by_id[round_.plate_id])
        }
        bin_ids = {b.id for b in bins}
        face_actions = {m.preparation_action_id for m in members if m.preparation_action_id}
        source_plan_ids = {
            r.id
            for r in rounds
            if r.purpose == "WORK_PLAN"
            and (
                (r.operation == "outbound.bin.work_plan@v1" and r.bin_work_id in bin_ids)
                or (
                    r.operation == "outbound.return_rack.work_plan@v1"
                    and r.source_preparation_action_id in face_actions
                )
            )
        }
        decisions = {}
        ng_plates = set()
        for plate in plates:
            if material_state.cancelled_and_drained(plate):
                continue
            decision = await self._final_material(session, plate)
            if decision is not None:
                if decision[0]["result"] == "REJECT":
                    ng_plates.add(plate.id)
                else:
                    decisions[plate.id] = decision[0]
        replacements = [
            p
            for p in plates
            if p.id in decisions
            and p.parent_cancelled_at_ms is None
            and decisions[p.id].get("target_preparation") == "REPLACE"
            and decisions[p.id]["target_locator"]["rack_id"] != job.origin.rack_id
            and p.put_call_key is None
        ]
        # Source plans can prepare either input while the scanner holds the replacing plate.
        # Only an authorized replacement may disregard source-only work.
        replacement_rounds = source_plan_ids if replacements else set()
        waiting_picks = {
            p.id
            for p in plates
            if p.pick_command_code is None
            and (
                p.grant_round_id in replacement_rounds
                or (replacements and p.grant_kind == "EMPTY_RETRY")
            )
            and await self._grant(session, p)
        }
        if any(
            (r.purpose != "MATERIAL_DECIDE" or r.id in current_material_round_ids)
            and (
                (r.id not in replacement_rounds and (r.unresolved or r.consumed_at_ms is None))
                or (r.plate_id is not None and r.plate_id not in plate_ids)
                or (r.purpose == "WORK_PLAN" and r.id not in source_plan_ids)
            )
            for r in rounds
        ):
            return "CONTINUE"
        for plate in plates:
            if (
                plate.id in decisions
                or (replacements and plate.id in ng_plates)
                or plate.id in waiting_picks
                or material_state.cancelled_and_drained(plate)
            ):
                continue
            if not await self.closed(session, plate):
                return "CONTINUE"
        if replacements:
            for plate in plates:
                decision = decisions.get(plate.id)
                if (
                    decision
                    and decision["target_locator"]["rack_id"] == job.origin.rack_id
                    and await self._result(session, plate, "put") is None
                ):
                    return "CONTINUE"
            return "NONE" if await self.target_clear(session, job_id=job.id) else "CONTINUE"
        if not bins and not members:
            return "CONTINUE"
        if supplies:
            progress = await self._covered_supply_progress(session, task, supplies)
            if progress is None:
                return "UNKNOWN"
            from .task_flow import supply_member_closed

            for member in supplies:
                facts = [
                    p
                    for p in progress
                    if (p.source.plan_revision, p.source.rack_id, p.source.rack_face)
                    == (member.plan_revision, member.rack_id, member.rack_face)
                ]
                if any(p.task_id != task.task_id for p in facts) or not supply_member_closed(
                    member, facts, inputs
                ):
                    return "CONTINUE"
        from .task_flow import withdrawn_outbound_source

        for member in members:
            if not await self.face_source_terminal(
                session, member
            ) and not await withdrawn_outbound_source(
                session,
                dispatch=self.dispatch,
                task=task,
                member=member,
                inputs=inputs,
                plates=plates,
            ):
                return "CONTINUE"
        for work in bins:
            if work.production_hold_reason or work.business_type != "outbound":
                return "CONTINUE"
            if any(p.bin_work_id == work.id for p in plates):
                if not await self._subject_closed(session, bin_work_id=work.id, reports=False):
                    return "CONTINUE"
            else:
                # Reuse the common strict original NO_WORK chain; no plate/report branch applies.
                from .task_flow import TaskFlow

                if not await TaskFlow(
                    self.requests, roller=self.roller, dispatch=self.dispatch
                )._bin_terminal(session, work):
                    return "CONTINUE"
        if any([await self._result(session, plate, "put") is None for plate in plates]):
            return "CONTINUE"
        if task.status not in ("COMPLETED", "CANCELLED"):
            return "CONTINUE"
        return "NONE"
