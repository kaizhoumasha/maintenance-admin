"""Transactional S1 task and plan operations for the AUTO host."""

import hashlib
import json
from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import func, literal, select

from app.businesses._components.bin_roller.ports import SourceFaceRef, SupplyChange
from app.businesses._components.bin_roller.service import BinRoller
from app.businesses._components.sorting_task.contracts import PrepareAccepted, validate_task_branch
from app.businesses._components.sorting_task.material_models import (
    SortingDecisionRound,
    SortingMaterial,
    SortingRack,
    TargetRack,
)
from app.businesses._components.sorting_task.ports import ForceCloseRequest, TaskOwnerRef
from app.businesses._components.sorting_task.queue import insert_issued, prepare_next, queue_changes
from app.businesses._components.sorting_task.request.sorting_task_completion_confirm_v1 import (
    CompletionConfirm,
)
from app.core.clock import unix_ms
from app.integrations.wms_callback import Accepted, Conflict, Duplicate, Rejected, Unavailable
from app.models import WorkLine
from app.reliable import ScopeRef

from ._execution_facts import accepted_prepare
from .archive import archive_guard
from .intent import intent_id
from .material_cancel import stop_materials
from .models import (
    AutoBinWork,
    AutoInboundSourceMember,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoSupplyMember,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from .queue import Cancellation


def _digest(payload) -> str:
    data = payload.model_dump(mode="json", exclude_none=True)
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


class AutoTaskService:
    """Owns task identity, contiguous plan versions, queue changes and cancellation."""

    def __init__(self, *, wms=None, roller: BinRoller | None = None):
        self.wms = wms
        # The unassembled S1 foundation does not deliver supply; S6 must inject its roller.
        self.roller = roller

    async def task_review(self, session, *, task_id: str) -> dict:
        """Read the first outstanding reason without updating the shared task row."""
        reasons = []
        for model, status, reason in (
            (
                SortingMaterial,
                SortingMaterial.business_status,
                func.coalesce(SortingMaterial.review_reason, "MATERIAL_REVIEW"),
            ),
            (
                AutoBinWork,
                AutoBinWork.status,
                func.coalesce(AutoBinWork.production_hold_reason, "BIN_REVIEW"),
            ),
            (SortingRack, SortingRack.status, literal("RACK_REVIEW")),
        ):
            reasons.append(
                select(reason)
                .select_from(model)
                .where(model.task_id == task_id, status == "REVIEW")
                .order_by(model.id)
                .limit(1)
                .scalar_subquery()
            )
        reason = await session.scalar(select(func.coalesce(*reasons)))
        return {"review_required": reason is not None, "review_reason": reason}

    async def archive_guard(self, ctx, payload):
        return await archive_guard(ctx, payload)

    async def force_close_task(self, session, request: ForceCloseRequest):
        # Match normal admission: a task lock taken before the line can
        # deadlock with a material transaction inserting a task foreign key.
        task = await self._task(session, request.task_id)
        if task is None:
            raise ValueError("task not found")
        if task.status == "COMPLETED":
            raise ValueError("completed task cannot be force closed")
        already_closed = task.status == "CANCELLED"
        now_ms = unix_ms(datetime.now(UTC))
        basis = {"kind": "FORCE_CLOSE", "source": request.source, "reason": request.reason}
        for rack in await session.scalars(
            select(SortingRack)
            .where(
                SortingRack.task_id == task.task_id, SortingRack.status.in_(("PLANNED", "ACTIVE"))
            )
            .order_by(SortingRack.id)
            .with_for_update()
        ):
            rack.status, rack.cancelled_at_ms, rack.cancel_basis = "CANCELLED", now_ms, basis
            rack.pending = False
        await self._stop_bins(session, task, now_ms, basis)
        await stop_materials(session, task.task_id, now_ms, basis)
        if already_closed:
            return {"task_id": task.task_id, "status": task.status, "idempotent": True}
        task.status = "CANCELLED"
        task.cancel_reason = request.reason
        task.pending = True
        if self.roller is not None:
            # Control requests and registered releases still own their original results.
            retained = set(
                await session.scalars(
                    select(AutoTaskRequest.message_id).where(
                        AutoTaskRequest.task_id == task.task_id, AutoTaskRequest.unresolved
                    )
                )
            )
            # A previous member withdrawal may already have cancelled the BIN.
            pending_arrivals = tuple(
                await session.scalars(
                    select(AutoBinWork.arrival_id).where(
                        AutoBinWork.task_id == task.task_id,
                        AutoBinWork.release_command_code.is_not(None),
                        AutoBinWork.release_consumed_at_ms.is_(None),
                        AutoBinWork.arrival_id.is_not(None),
                    )
                )
            )
            for arrival_id in pending_arrivals:
                release = await self.roller.get_scan2_release_result(session, arrival_id=arrival_id)
                if release and release.message_id is not None:
                    retained.add(release.message_id)
            await self.roller.close_scope(
                session,
                ScopeRef(self.roller.context.domain, "TASK", request.task_id),
                reason="TASK_CANCELLED",
                preserve_bin_passage_ids=pending_arrivals,
                preserve_message_ids=tuple(retained),
            )
        await self._force_close_confirmation(session, task)
        await session.flush()
        return {"task_id": task.task_id, "status": task.status, "idempotent": False}

    async def _force_close_confirmation(self, session, task):
        if not self.wms:
            return
        existing = await session.scalar(
            select(AutoTaskRequest)
            .where(
                AutoTaskRequest.task_id == task.task_id,
                AutoTaskRequest.purpose == "COMPLETION",
                AutoTaskRequest.unresolved.is_(True),
            )
            .order_by(AutoTaskRequest.id.desc())
        )
        if existing is not None:
            return
        operation_id = intent_id(session, "force_close", task.task_id, task.plan_revision)
        payload = CompletionConfirm(
            task_id=task.task_id, last_applied_plan_revision=task.plan_revision
        )
        message = await self.wms.send(
            session,
            payload,
            operation_id=operation_id,
            scope=ScopeRef("smt_auto", "TASK", task.task_id),
        )
        session.add(
            AutoTaskRequest(
                task_id=task.task_id,
                purpose="COMPLETION",
                operation="sorting.task.completion_confirm@v1",
                operation_id=operation_id,
                message_id=message.message_id,
                requested_plan_revision=task.plan_revision,
                request_data=payload.model_dump(mode="json"),
            )
        )

    async def read_task_owner(self, session, *, task_id):
        task = await session.get(AutoTask, task_id, populate_existing=True)
        return (
            None
            if task is None
            else TaskOwnerRef(
                task.task_id,
                "smt_auto",
                task.task_type,
                task.business_type,
                task.work_line_id,
                task.workline_code,
            )
        )

    async def prepare_next(self, session, *, work_line_id, now_ms, candidate_id=None):
        """Caller owns transaction/isolation; the line lock serializes its execution slot."""
        line = await session.get(
            WorkLine, work_line_id, with_for_update=True, populate_existing=True
        )
        prepared = await prepare_next(
            session,
            AutoTask.__table__,
            line=line,
            owner_domain="smt_auto",
            now_ms=now_ms,
            wms=self.wms,
            candidate_id=candidate_id,
        )
        if prepared is None:
            return None
        payload, operation_id, message_id = prepared
        task = await session.get(AutoTask, payload.task_id, populate_existing=True)
        session.add(
            AutoTaskRequest(
                task_id=task.task_id,
                purpose="PREPARE",
                operation="sorting.task.prepare@v1",
                operation_id=operation_id,
                message_id=message_id,
                request_data=payload.model_dump(mode="json"),
            )
        )
        await session.flush()
        return task.task_id

    async def _prepare(self, session, task):
        requests = (
            await session.scalars(
                select(AutoTaskRequest)
                .where(
                    AutoTaskRequest.task_id == task.task_id,
                    AutoTaskRequest.purpose == "PREPARE",
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).all()
        if len(requests) != 1 or requests[0].operation != "sorting.task.prepare@v1":
            return None
        return requests[0]

    async def advance_prepare(self, session, *, task_id, now_ms):
        task = await self._task(session, task_id)
        if task is None:
            return "NOT_FOUND"
        original = await self._prepare(session, task)
        if original is None:
            return task.status
        if original.request_data != {"task_id": task.task_id, "workline_code": task.workline_code}:
            return task.status
        if original.unresolved:
            result = await self.wms.get_result(
                session,
                message_id=original.message_id,
                operation=original.operation,
                operation_id=original.operation_id,
            )
            if (
                (result.message_id, result.operation, result.operation_id)
                != (original.message_id, original.operation, original.operation_id)
                or result.availability != "FOUND"
                or result.response_state != "VALID"
            ):
                return task.status
            try:
                PrepareAccepted.parse(
                    result.http_status, result.response_code, result.response_data
                )
            except ValueError:
                return task.status
            original.response_snapshot = {
                "http_status": result.http_status,
                "code": result.response_code,
                "data": result.response_data,
                "timestamp": result.response_timestamp,
            }
            if original.response_recorded_at_ms is None:
                original.response_recorded_at_ms = now_ms
            original.consumed_at_ms = now_ms
            original.unresolved = False
        elif not accepted_prepare(task, (original,)):
            return task.status

        task.prepare_accepted = True
        if task.prepare_accepted_at_ms is None:
            task.prepare_accepted_at_ms = original.consumed_at_ms
        if task.prepare_response_timestamp is None:
            task.prepare_response_timestamp = original.response_snapshot.get("timestamp")
        if task.status == "CANCELLED":
            task.pending = False
        return task.status

    async def recheck_task_plan(self, ctx, payload, original_response):
        original = await self._input(ctx, payload.task_id)
        if original is None or original.disposition != "BLOCKED":
            return None
        if original.business_outcome != {
            "code": original_response["code"],
            "data": original_response["data"],
        }:
            return None
        if (
            original.effective_digest != _digest(payload)
            or original.request_timestamp != ctx.timestamp
        ):
            raise Conflict({"reason_code": "IDEMPOTENCY_CONFLICT"})
        try:
            return await self.accept_task_plan_delta(ctx, payload)
        except Rejected as refusal:
            reason = refusal.reason_code

            def close_original():
                original.disposition, original.block_reason = "REJECTED", None
                original.business_outcome = {"code": "REJECTED", "data": {"reason_code": reason}}

            return Rejected(reason, after_recheck_rollback=close_original)

    async def accept_task_issued(self, ctx, payload):
        session = ctx.session
        validate_task_branch(payload, task_type="AUTO", business_type=payload.business_type)
        line = await ctx.session.scalar(
            select(WorkLine)
            .where(WorkLine.line_code == payload.workline_code)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        existing = await session.get(
            AutoTask, payload.task_id, with_for_update=True, populate_existing=True
        )
        digest = _digest(payload)
        if existing is not None:
            prior = await session.scalar(
                select(AutoTaskInput)
                .execution_options(populate_existing=True)
                .where(
                    AutoTaskInput.task_id == payload.task_id,
                    AutoTaskInput.operation == ctx.operation,
                    AutoTaskInput.operation_id == ctx.operation_id,
                )
            )
            if (
                prior
                and prior.effective_digest == digest
                and prior.request_timestamp == ctx.timestamp
            ):
                return Duplicate({"task_id": payload.task_id})
            raise Conflict({"reason_code": "IDEMPOTENCY_CONFLICT"})
        if line is None:
            raise Conflict({"reason_code": "REFERENCE_CONFLICT"})
        if not line.is_enabled or line.business_code != "smt_auto":
            raise Conflict({"reason_code": "STATE_CONFLICT"})
        if not await insert_issued(ctx, AutoTask.__table__, payload, work_line_id=line.id):
            raise Conflict({"reason_code": "STATE_CONFLICT"})
        session.add(
            AutoTaskInput(
                task_id=payload.task_id,
                operation=ctx.operation,
                operation_id=ctx.operation_id,
                request_timestamp=ctx.timestamp,
                first_received_at_ms=ctx.timestamp,
                effective_digest=digest,
                contract_version="v1",
                effective_request=payload.model_dump(mode="json"),
                disposition="APPLIED",
                applied_queue_revision=payload.queue_revision,
            )
        )
        return Accepted({"task_id": payload.task_id, "queue_revision": payload.queue_revision})

    async def accept_task_queue_changed(self, ctx, payload):
        task = await self._task(ctx.session, payload.task_id)
        if task is None:
            raise Conflict({"reason_code": "REFERENCE_CONFLICT"})
        validate_task_branch(payload, task_type=task.task_type, business_type=task.business_type)
        if task.queue_revision >= payload.queue_revision:
            prior = await self._input(ctx, payload.task_id)
            if (
                prior
                and prior.effective_digest == _digest(payload)
                and prior.request_timestamp == ctx.timestamp
            ):
                return Duplicate({"task_id": payload.task_id})
            raise Conflict({"reason_code": "IDEMPOTENCY_CONFLICT"})
        line = await ctx.session.get(WorkLine, task.work_line_id)
        if (
            line is None
            or not line.is_enabled
            or line.business_code != "smt_auto"
            or line.line_code != task.workline_code
        ):
            raise Conflict({"reason_code": "STATE_CONFLICT"})
        values = queue_changes(
            payload,
            status=task.status,
            queue_revision=task.queue_revision,
            dispatch_sequence=task.dispatch_sequence,
            not_before=task.not_before_ms,
        )
        if isinstance(values, Conflict):
            raise values
        task.queue_revision = payload.queue_revision
        if "dispatch_sequence" in values:
            task.dispatch_sequence = values["dispatch_sequence"]
        if "not_before" in values:
            task.not_before_ms = values["not_before"]
        session = ctx.session
        session.add(
            self._input_row(ctx, task, payload, applied_queue_revision=payload.queue_revision)
        )
        return Accepted({"task_id": task.task_id, "queue_revision": task.queue_revision})

    async def accept_task_plan_delta(self, ctx, payload):
        task = await self._task(ctx.session, payload.task_id)
        if task is None:
            raise Conflict({"reason_code": "REFERENCE_CONFLICT"})
        validate_task_branch(payload, task_type=task.task_type, business_type=task.business_type)
        digest = _digest(payload)
        original = await self._input(ctx, payload.task_id)
        if original is not None:
            if original.effective_digest != digest or original.request_timestamp != ctx.timestamp:
                raise Conflict({"reason_code": "IDEMPOTENCY_CONFLICT"})
            if original.disposition in {"APPLIED", "DUPLICATE"}:
                return Duplicate()
        if task.status not in {"PREPARING", "EXECUTING"}:
            raise Conflict({"reason_code": "STATE_CONFLICT"})
        prepare = await self._prepare(ctx.session, task)
        if prepare is None or prepare.request_data != {
            "task_id": task.task_id,
            "workline_code": task.workline_code,
        }:
            raise Conflict({"reason_code": "STATE_CONFLICT"})
        line = await ctx.session.get(
            WorkLine, task.work_line_id, with_for_update=True, populate_existing=True
        )
        if line is None or line.line_code != task.workline_code or line.business_code != "smt_auto":
            raise Conflict({"reason_code": "STATE_CONFLICT"})
        reason, outcome = None, None
        if not line.is_enabled:
            reason, outcome = "WORKLINE_DISABLED", Conflict({"reason_code": "STATE_CONFLICT"})
        elif task.prepare_accepted_at_ms is None or prepare.unresolved:
            reason, outcome = "PREPARE_PENDING", Unavailable()
        elif payload.plan_revision > task.plan_revision + 1:
            reason, outcome = "MISSING_REVISION", Conflict({"reason_code": "REVISION_CONFLICT"})
        if outcome is not None:
            row = original or self._input_row(ctx, task, payload)
            row.disposition, row.block_reason = "BLOCKED", reason
            row.requested_revision = payload.plan_revision
            row.business_outcome = {
                "code": "UNAVAILABLE" if isinstance(outcome, Unavailable) else "CONFLICT",
                "data": getattr(outcome, "data", {}),
            }
            ctx.session.add(row)
            return outcome
        prior = await session_scalar(ctx, payload.task_id, payload.plan_revision)
        if prior is not None and payload.plan_revision == task.plan_revision:
            if prior.effective_digest == digest:
                row = original or self._input_row(ctx, task, payload)
                row.disposition, row.canonical_input_id = "DUPLICATE", prior.id
                row.block_reason, row.business_outcome = None, None
                ctx.session.add(row)
                return Duplicate()
        if payload.plan_revision != task.plan_revision + 1:
            raise Conflict({"reason_code": "REVISION_CONFLICT"})
        if (
            task.task_type == "AUTO"
            and task.business_type == "outbound"
            and payload.target_rack is not None
        ):
            applied = await ctx.session.scalars(
                select(AutoTaskInput).where(
                    AutoTaskInput.task_id == task.task_id,
                    AutoTaskInput.disposition == "APPLIED",
                )
            )
            plate_authorized = await ctx.session.scalar(
                select(AutoOutboundPlate.id).where(
                    AutoOutboundPlate.task_id == task.task_id,
                    AutoOutboundPlate.final_decision_round_id.is_not(None),
                )
            )
            if any(row.effective_request.get("target_rack") for row in applied) or plate_authorized:
                raise Rejected("INVALID_DATA")
        task.plan_revision = payload.plan_revision
        task.status = "EXECUTING"
        row = original or self._input_row(ctx, task, payload)
        row.disposition, row.applied_plan_revision = "APPLIED", payload.plan_revision
        row.block_reason, row.business_outcome = None, None
        ctx.session.add(row)
        await ctx.session.flush()
        assignment = dict(
            work_line_id=task.work_line_id,
            workline_code=task.workline_code,
            task_type=task.task_type,
            plan_operation_id=ctx.operation_id,
            plan_snapshot=row.effective_request,
        )
        if payload.target_rack is not None:
            ctx.session.add(
                TargetRack(
                    **assignment,
                    task_id=task.task_id,
                    plan_input_id=row.id,
                    plan_revision=payload.plan_revision,
                    rack_id=payload.target_rack.rack_id,
                    rack_face=payload.target_rack.rack_face,
                    rack_array_index=0,
                    rack_role="TARGET",
                )
            )
        for rack_index, rack in enumerate(payload.added_bin_source_racks or []):
            for face_index, face in enumerate(rack.rack_face):
                ctx.session.add(
                    AutoSupplyMember(
                        **assignment,
                        task_id=task.task_id,
                        plan_input_id=row.id,
                        plan_revision=payload.plan_revision,
                        rack_id=rack.rack_id,
                        rack_face=face,
                        rack_array_index=rack_index,
                        face_array_index=face_index,
                        supply_change_id=ctx.operation_id,
                    )
                )
        for rack_index, rack in enumerate(payload.added_source_racks or []):
            ctx.session.add(
                AutoInboundSourceMember(
                    **assignment,
                    task_id=task.task_id,
                    plan_input_id=row.id,
                    plan_revision=payload.plan_revision,
                    rack_id=rack.rack_id,
                    rack_array_index=rack_index,
                )
            )
        for rack_index, rack in enumerate(payload.added_return_racks or []):
            for face in rack.rack_faces:
                ctx.session.add(
                    AutoOutboundSourceMember(
                        **assignment,
                        rack_role="RETURN",
                        task_id=task.task_id,
                        plan_input_id=row.id,
                        plan_revision=payload.plan_revision,
                        rack_id=rack.rack_id,
                        rack_face=face,
                        rack_array_index=rack_index,
                    )
                )
        await self._supply_change(
            ctx.session,
            task,
            row,
            added=tuple(
                SourceFaceRef(payload.plan_revision, rack.rack_id, face)
                for rack in payload.added_bin_source_racks or []
                for face in rack.rack_face
            ),
        )
        return Accepted()

    async def accept_task_cancel(self, ctx, payload):
        task = await self._task(ctx.session, payload.task_id)
        if task is None:
            raise Conflict({"reason_code": "REFERENCE_CONFLICT"})
        validate_task_branch(payload, task_type=task.task_type, business_type=task.business_type)
        prior = await self._input(ctx, payload.task_id)
        if prior is not None:
            if (
                prior.effective_digest == _digest(payload)
                and prior.request_timestamp == ctx.timestamp
            ):
                return Duplicate()
            raise Conflict({"reason_code": "IDEMPOTENCY_CONFLICT"})
        if payload.cancel_scope == "TASK":
            if task.status not in {"QUEUED", "PREPARING"} or task.plan_revision != 0:
                raise Conflict({"reason_code": "STATE_CONFLICT"})
            Cancellation(payload.task_id, ctx.parsed.get("cancel_reason", "WMS_CANCEL")).apply(
                task, closed_at_ms=unix_ms(datetime.now(UTC))
            )
            ctx.session.add(self._input_row(ctx, task, payload))
            basis = {"kind": "TASK", "operation_id": ctx.operation_id}
            await self._stop_bins(ctx.session, task, ctx.timestamp, basis)
            await stop_materials(ctx.session, task.task_id, ctx.timestamp, basis)
            return Accepted()
        if payload.cancel_scope != "PLAN_MEMBERS":
            raise Rejected("INVALID_DATA")
        members = []
        for selectors, model in (
            (payload.bin_source_racks, AutoSupplyMember),
            (payload.source_racks, AutoInboundSourceMember),
            (payload.direct_pick_sources, AutoOutboundSourceMember),
        ):
            for selector in selectors or []:
                faces = (
                    selector.rack_face
                    if model is AutoSupplyMember
                    else [selector.rack_face if model is AutoOutboundSourceMember else None]
                )
                for face in faces:
                    selected = await self._members(
                        ctx, task.task_id, selector.plan_revision, selector.rack_id, face, model
                    )
                    members.extend(selected)
        row = self._input_row(ctx, task, payload)
        ctx.session.add(row)
        await ctx.session.flush()
        withdrawn = []
        cancelled = []
        basis = {"kind": "PLAN_MEMBERS", "operation_id": ctx.operation_id, "input_id": row.id}
        for member in members:
            if member.withdrawn_by_input_id is None:
                if isinstance(member, AutoSupplyMember):
                    withdrawn.append(
                        SourceFaceRef(member.plan_revision, member.rack_id, member.rack_face)
                    )
                member.withdrawn_by_input_id = row.id
                member.withdrawn_at_ms = ctx.timestamp
                member.status, member.cancel_basis, member.pending = "CANCELLED", basis, False
                cancelled.append(member.id)
        if cancelled:
            await self._stop_bins(ctx.session, task, ctx.timestamp, basis, rack_ids=cancelled)
            await stop_materials(
                ctx.session, task.task_id, ctx.timestamp, basis, rack_ids=cancelled
            )
        await self._supply_change(ctx.session, task, row, withdrawn=tuple(withdrawn))
        return Accepted()

    async def _stop_bins(self, session, task, now_ms, basis, *, rack_ids=None):
        has_plan = (
            select(SortingDecisionRound.id)
            .where(
                SortingDecisionRound.task_id == task.task_id,
                SortingDecisionRound.sorting_bin_id == AutoBinWork.id,
                SortingDecisionRound.purpose == "WORK_PLAN",
                SortingDecisionRound.unresolved,
            )
            .exists()
        )
        rows = await session.execute(
            select(AutoBinWork, has_plan)
            .where(
                AutoBinWork.task_id == task.task_id,
                AutoBinWork.sorting_rack_id.in_(rack_ids) if rack_ids is not None else True,
                AutoBinWork.status.in_(("PENDING", "AT_SCAN2")),
            )
            .order_by(AutoBinWork.id)
            .with_for_update()
        )
        for work, unresolved in rows:
            work.status, work.cancelled_at_ms, work.cancel_basis = (
                "CANCELLED",
                now_ms,
                basis,
            )
            work.pending = bool(
                (work.release_command_code and work.release_consumed_at_ms is None) or unresolved
            )

    async def _supply_change(self, session, task, row, *, added=(), withdrawn=()):
        if not added and not withdrawn:
            return
        change = SupplyChange(task.work_line_id, task.task_id, row.operation_id, added, withdrawn)
        row.supply_change_id = change.change_id
        row.supply_change = {
            "added": [asdict(source) for source in added],
            "withdrawn": [asdict(source) for source in withdrawn],
        }
        await session.flush()
        if self.roller is not None:
            await self.roller.apply_supply_change(session, change)

    async def _members(
        self, ctx, task_id, plan_revision, rack_id, rack_face, model=AutoSupplyMember
    ):
        return tuple(
            await ctx.session.scalars(
                select(model)
                .where(
                    model.task_id == task_id,
                    model.plan_revision == plan_revision,
                    model.rack_id == rack_id,
                    *(
                        (model.rack_face == rack_face,)
                        if rack_face is not None and hasattr(model, "rack_face")
                        else ()
                    ),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )

    async def _task(self, session, task_id):
        line_id = await session.scalar(
            select(AutoTask.work_line_id).where(AutoTask.task_id == task_id)
        )
        if line_id is None:
            return None
        await session.get(WorkLine, line_id, with_for_update=True, populate_existing=True)
        return await session.get(AutoTask, task_id, with_for_update=True, populate_existing=True)

    async def _input(self, ctx, task_id):
        return await ctx.session.scalar(
            select(AutoTaskInput)
            .execution_options(populate_existing=True)
            .where(
                AutoTaskInput.task_id == task_id,
                AutoTaskInput.operation == ctx.operation,
                AutoTaskInput.operation_id == ctx.operation_id,
            )
        )

    def _input_row(self, ctx, task, payload, **versions):
        return AutoTaskInput(
            task=task,
            operation=ctx.operation,
            operation_id=ctx.operation_id,
            request_timestamp=ctx.timestamp,
            first_received_at_ms=ctx.timestamp,
            effective_digest=_digest(payload),
            contract_version="v1",
            effective_request=payload.model_dump(mode="json"),
            disposition="APPLIED",
            **versions,
        )


async def session_scalar(ctx, task_id, revision):
    return await ctx.session.scalar(
        select(AutoTaskInput)
        .execution_options(populate_existing=True)
        .where(
            AutoTaskInput.task_id == task_id,
            AutoTaskInput.applied_plan_revision == revision,
        )
    )
