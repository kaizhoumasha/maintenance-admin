"""Task-only production flow; all writes use the caller's original transaction."""

from collections.abc import Mapping, Sequence

from sqlalchemy import or_, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._components.bin_roller.completion import supply_bypass_evidence
from app.businesses._components.bin_roller.ports import SourceFaceRef, SupplyChange
from app.businesses._components.bin_roller.service import BinRoller
from app.businesses._components.sorting_task.contracts import CompletionDecision
from app.businesses._components.sorting_task.ports import ForceCloseRequest, TaskOwnerRef
from app.businesses._components.sorting_task.queue import insert_issued, prepare_next, queue_changes
from app.businesses._components.sorting_task.request.sorting_task_completion_confirm_v1 import (
    CompletionConfirm,
)
from app.businesses.runtime import Capabilities
from app.core.clock import unix_ms
from app.core.identifiers import uuid7
from app.integrations.wms_callback import (
    Accepted,
    CallbackContext,
    Conflict,
    Duplicate,
    Outcome,
    Unavailable,
)
from app.models import WorkLine
from app.reliable import ScopeRef

from .contracts import (
    Cancel,
    Issued,
    PlanDelta,
    PrepareAccepted,
    QueueChanged,
    validate_task_branch,
)
from .manual_rack_flow import ManualRackFlow
from .models import BIN_COMPLETION_OPERATION, RACK_COMPLETION_OPERATIONS
from .repository import TaskRepository


class SmtManualTaskFlow:
    async def force_close_task(self, session, request: ForceCloseRequest):
        task_table = self.repository.tables["task"]
        result = await session.execute(
            select(task_table).where(task_table.c.task_id == request.task_id).with_for_update()
        )
        task = result.mappings().one_or_none()
        if task is None:
            raise ValueError("task not found")
        if task["status"] == "COMPLETED":
            raise ValueError("completed task cannot be force closed")
        if task["status"] == "CANCELLED":
            return {"task_id": request.task_id, "status": "CANCELLED", "idempotent": True}
        requests = self.repository.tables["request"]
        existing = await session.scalar(
            select(requests.c.operation_id)
            .where(
                requests.c.kind == "COMPLETION_CONFIRM",
                requests.c.task_id == request.task_id,
                requests.c.state.in_(("REQUESTED", "WAITING")),
            )
            .order_by(requests.c.operation_id.desc())
        )
        if existing is None:
            operation_id = str(uuid7())
            payload = CompletionConfirm(
                task_id=request.task_id,
                last_applied_plan_revision=task["plan_revision"],
            )
            message = await self.capabilities.wms.send(
                session,
                payload,
                operation_id=operation_id,
                scope=ScopeRef(self.roller.context.domain, "TASK", request.task_id),
            )
            await session.execute(
                requests.insert().values(
                    kind="COMPLETION_CONFIRM",
                    operation="sorting.task.completion_confirm@v1",
                    operation_id=operation_id,
                    task_id=request.task_id,
                    work_line_id=task["work_line_id"],
                    message_id=message.message_id,
                    request_snapshot=payload.model_dump(mode="json"),
                    plan_revision=task["plan_revision"],
                    basis={},
                    state="REQUESTED",
                )
            )
            await session.execute(
                task_table.update()
                .where(task_table.c.task_id == request.task_id)
                .values(
                    confirmation_operation_id=operation_id,
                )
            )
        await session.execute(
            task_table.update()
            .where(task_table.c.task_id == request.task_id)
            .values(
                status="CANCELLED",
                cancel_reason=request.reason,
                closed_at_ms=unix_ms(self.capabilities.wms.clock()),
                pending=True,
            )
        )
        return {"task_id": request.task_id, "status": "CANCELLED", "idempotent": False}

    def __init__(
        self,
        capabilities: Capabilities,
        roller: BinRoller,
        *,
        repository: TaskRepository | None = None,
        first_plan_wait_ms: int | None = None,
    ) -> None:
        if first_plan_wait_ms is not None and (
            type(first_plan_wait_ms) is not int or first_plan_wait_ms <= 0
        ):
            raise ValueError("first_plan_wait_ms must be a positive integer or None")
        self.first_plan_wait_ms = first_plan_wait_ms
        self.capabilities, self.roller = capabilities, roller
        self.repository = repository or TaskRepository()
        self.manual_racks = ManualRackFlow(capabilities, roller, repository=self.repository)

    async def read_task_owner(self, session: AsyncSession, *, task_id: str) -> TaskOwnerRef | None:
        task = await self.repository.task(session, task_id)
        return (
            None
            if task is None
            else TaskOwnerRef(
                task_id=task["task_id"],
                business_code="smt_manual",
                task_type=task["task_type"],
                business_type=task["business_type"],
                work_line_id=task["work_line_id"],
                workline_code=task["workline_code"],
            )
        )

    async def accept_task_issued(self, ctx: CallbackContext, payload: Issued) -> Outcome:
        existing = await self.repository.task(ctx.session, payload.task_id)
        if existing is not None:
            return Conflict({"reason_code": "STATE_CONFLICT"})
        line = await self.repository.line_by_code(ctx.session, payload.workline_code)
        if line is None:
            return Conflict({"reason_code": "REFERENCE_CONFLICT"})
        if (
            not line.is_enabled
            or line.business_code != "smt_manual"
            or payload.task_type != "MANUAL"
        ):
            return Conflict({"reason_code": "STATE_CONFLICT"})
        if await self.repository.task(ctx.session, payload.task_id, lock=True) is not None:
            return Conflict({"reason_code": "STATE_CONFLICT"})
        table = self.repository.tables["task"]
        if not await insert_issued(ctx, table, payload, work_line_id=line.id):
            return Conflict({"reason_code": "STATE_CONFLICT"})
        await self.repository.save_input(ctx, payload, applied=True)
        return Accepted()

    async def accept_task_queue_changed(
        self, ctx: CallbackContext, payload: QueueChanged
    ) -> Outcome:
        _, task = await self.repository.original(ctx.session, payload.task_id)
        if task is None:
            return Conflict({"reason_code": "REFERENCE_CONFLICT"})
        values = queue_changes(
            payload,
            status=task["status"],
            queue_revision=task["queue_revision"],
            dispatch_sequence=task["dispatch_sequence"],
            not_before=task["not_before_ms"],
        )
        if isinstance(values, Conflict):
            return values
        if "not_before" in values:
            values["not_before_ms"] = values.pop("not_before")
        await self.repository.save_task(
            ctx.session, payload.task_id, queue_revision=payload.queue_revision, **values
        )
        await self.repository.save_input(ctx, payload, applied=True)
        return Accepted()

    async def accept_task_plan_delta(self, ctx: CallbackContext, payload: PlanDelta) -> Outcome:
        line, task, jobs = await self.repository.original_dispatch_task(
            ctx.session, self.roller, payload.task_id
        )
        if task is None:
            return Conflict({"reason_code": "REFERENCE_CONFLICT"})
        validate_task_branch(
            payload, task_type=task["task_type"], business_type=task["business_type"]
        )
        if task["status"] not in {"PREPARING", "EXECUTING"}:
            await self.repository.save_input(ctx, payload, applied=False)
            return Conflict({"reason_code": "STATE_CONFLICT"})
        data = payload.model_dump(mode="json")
        plans = self.repository.tables["input"]
        if payload.plan_revision == task["plan_revision"]:
            original = await ctx.session.scalar(
                select(plans.c.payload).where(
                    plans.c.task_id == payload.task_id,
                    plans.c.plan_revision == payload.plan_revision,
                    plans.c.is_plan_record.is_(True),
                )
            )
            if original == data:
                await self.repository.save_input(ctx, payload, applied=True)
                return Duplicate()
            await self.repository.save_input(ctx, payload, applied=False)
            return Conflict({"reason_code": "REVISION_CONFLICT"})
        reason, outcome = None, None
        if not task["prepare_operation_id"]:
            outcome = Conflict({"reason_code": "STATE_CONFLICT"})
        elif (
            line is None
            or line.business_code != "smt_manual"
            or line.line_code != task["workline_code"]
        ):
            outcome = Conflict({"reason_code": "STATE_CONFLICT"})
        elif not line.is_enabled:
            reason, outcome = "WORKLINE_DISABLED", Conflict({"reason_code": "STATE_CONFLICT"})
        elif not task["prepare_accepted"]:
            reason, outcome = "PREPARE_PENDING", Unavailable()
        elif payload.plan_revision > task["plan_revision"] + 1:
            reason, outcome = "MISSING_REVISION", Conflict({"reason_code": "REVISION_CONFLICT"})
        elif payload.plan_revision < task["plan_revision"]:
            outcome = Conflict({"reason_code": "REVISION_CONFLICT"})
        elif (payload.target_rack and not line.position_bindings.get("TRANSFER_RACK")) or (
            payload.added_direct_picks and not line.position_bindings.get("RETURN_RACK")
        ):
            outcome = Conflict({"reason_code": "STATE_CONFLICT"})
        if outcome is not None:
            await self.repository.save_input(ctx, payload, applied=False, reason=reason)
            return outcome
        members = self.repository.tables["member"]
        added = tuple(
            SourceFaceRef(payload.plan_revision, rack.rack_id, face)
            for rack in payload.added_bin_source_racks or []
            for face in rack.rack_face
        )
        values = [
            dict(
                kind="BIN",
                assignment_kind="BIN_SOURCE_FACE",
                rack_role="SUPPLY",
                rack_id=face.rack_id,
                rack_face=face.rack_face,
                slot_id=None,
            )
            for face in added
        ]
        values.extend(
            dict(
                kind="DIRECT",
                assignment_kind="OUTBOUND_RETURN_FACE",
                rack_role="RETURN",
                rack_id=pick.source_locator.rack_id,
                rack_face=pick.source_locator.rack_face,
                slot_id=pick.source_locator.slot_id,
            )
            for pick in payload.added_direct_picks or []
        )
        for index, member in enumerate(values):
            await ctx.session.execute(
                members.insert().values(
                    task_id=payload.task_id,
                    plan_revision=payload.plan_revision,
                    member_order=index,
                    status="PENDING",
                    **member,
                )
            )
        await self.roller.apply_supply_change(
            ctx.session,
            SupplyChange(
                task["work_line_id"],
                payload.task_id,
                ctx.operation_id,
                added,
                (),
            ),
        )
        if added:
            await self.roller.rack_dispatch.note_facts_changed(
                ctx.session,
                job_ids=tuple(
                    j.id
                    for j in jobs
                    if j.origin.task_id == payload.task_id
                    and j.origin.rack_id in {f.rack_id for f in added}
                ),
            )
        await self.repository.save_task(
            ctx.session,
            payload.task_id,
            plan_revision=payload.plan_revision,
            status="EXECUTING",
            **(
                {"target_rack": payload.target_rack.model_dump(mode="json")}
                if payload.target_rack
                else {}
            ),
        )
        await self.repository.save_input(ctx, payload, applied=True)
        await ctx.session.execute(
            plans.update()
            .where(plans.c.operation == ctx.operation, plans.c.operation_id == ctx.operation_id)
            .values(is_plan_record=True)
        )
        await self._register_task_rack_candidates(ctx.session, task_id=payload.task_id)
        return Accepted()

    async def _register_task_rack_candidates(self, session: AsyncSession, *, task_id: str) -> None:
        from app.businesses._components.bin_roller.rack_flow import select_supply_cycle

        task = await self.repository.task(session, task_id)
        if not task or task["status"] != "EXECUTING" or not task["prepare_accepted"]:
            return
        current = await self.roller.production.read_current_task(
            session, work_line_id=task["work_line_id"]
        )
        if (
            not current.is_valid
            or current.task_id != task_id
            or await self.repository.has_pending_plan(session, task_id)
        ):
            return
        await self.manual_racks.reconcile_task(
            session, task_id=task_id, register_only=True, roles=("TRANSFER",)
        )
        repo = self.roller.repository(task["work_line_id"])
        faces = repo.tables["face_work"]
        members = self.repository.tables["member"]
        ordered = (
            (
                await session.execute(
                    select(members)
                    .where(members.c.task_id == task_id, members.c.status == "PENDING")
                    .order_by(members.c.plan_revision, members.c.member_order)
                )
            )
            .mappings()
            .all()
        )
        supply_faces = (
            (
                await session.execute(
                    select(faces).where(
                        *repo.scoped(faces),
                        faces.c.purpose == "SUPPLY",
                        faces.c.scope_id == task_id,
                        faces.c.demand_state == "ACTIVE",
                    )
                )
            )
            .mappings()
            .all()
        )
        by_source = {
            (face["plan_revision"], face["rack_id"], face["rack_face"]): face
            for face in supply_faces
        }
        for revision in sorted({m["plan_revision"] for m in ordered}):
            for member in ordered:
                if member["plan_revision"] != revision or member["kind"] != "BIN":
                    continue
                face = by_source.get((revision, member["rack_id"], member["rack_face"]))
                if face and face["rack_job_id"] is None:
                    cycle = await select_supply_cycle(self.roller, session, face["id"])
                    if cycle:
                        await repo.bind_supply(session, demand_id=face["id"], cycle_id=cycle)
            await self.manual_racks.reconcile_task(
                session,
                task_id=task_id,
                register_only=True,
                roles=("RETURN",),
                through_revision=revision,
            )

    async def recheck_task_plan(
        self, ctx: CallbackContext, payload: PlanDelta, original_response: Mapping
    ) -> Outcome | None:
        original = await self.repository.input(ctx.session, ctx.operation, ctx.operation_id)
        if original is None or original["state"] == "APPLIED":
            return None
        reasons = {
            "PREPARE_PENDING": ("UNAVAILABLE", {}),
            "MISSING_REVISION": ("CONFLICT", {"reason_code": "REVISION_CONFLICT"}),
            "WORKLINE_DISABLED": ("CONFLICT", {"reason_code": "STATE_CONFLICT"}),
        }
        expected = reasons.get(original["reason"])
        if expected is None or (original_response["code"], original_response["data"]) != expected:
            return None
        return await self.accept_task_plan_delta(ctx, payload)

    async def accept_task_cancel(self, ctx: CallbackContext, payload: Cancel) -> Outcome:
        _, task, jobs = await self.repository.original_dispatch_task(
            ctx.session, self.roller, payload.task_id
        )
        if task is None:
            return Conflict({"reason_code": "REFERENCE_CONFLICT"})
        validate_task_branch(
            payload, task_type=task["task_type"], business_type=task["business_type"]
        )
        if payload.cancel_scope == "TASK":
            if task["status"] not in {"QUEUED", "PREPARING"} or task["plan_revision"] != 0:
                return Conflict({"reason_code": "STATE_CONFLICT"})
            await self.repository.save_task(
                ctx.session, payload.task_id, status="CANCELLED", closed_at_ms=ctx.timestamp
            )
            await self.repository.stop_bin_scheduling(ctx.session, payload.task_id)
            await self.roller.close_scope(
                ctx.session,
                ScopeRef(self.roller.context.domain, "TASK", payload.task_id),
                reason="TASK_CANCELLED",
            )
        else:
            table = self.repository.tables["member"]
            rows = (
                (
                    await ctx.session.execute(
                        select(table)
                        .where(
                            table.c.task_id == payload.task_id,
                            table.c.status == "PENDING",
                        )
                        .with_for_update()
                    )
                )
                .mappings()
                .all()
            )
            bins = {
                (item.plan_revision, item.rack_id, face)
                for item in payload.bin_source_racks or []
                for face in item.rack_face
            }
            selected, withdrawn = [], []
            for row in rows:
                key = (row["plan_revision"], row["rack_id"], row["rack_face"])
                matches = row["kind"] == "BIN" and key in bins
                if row["kind"] == "DIRECT":
                    matches = any(
                        key == (item.plan_revision, item.rack_id, item.rack_face)
                        and (item.slot_ids is None or row["slot_id"] in item.slot_ids)
                        for item in payload.direct_pick_sources or []
                    )
                if matches:
                    selected.append(row["rack_assignment_id"])
                    if row["kind"] == "BIN":
                        withdrawn.append(SourceFaceRef(*key))
            if selected:
                await ctx.session.execute(
                    table.update()
                    .where(table.c.rack_assignment_id.in_(selected))
                    .values(
                        status="CANCELLED",
                        cancelled_operation_id=ctx.operation_id,
                    )
                )
            await self.roller.apply_supply_change(
                ctx.session,
                SupplyChange(
                    task["work_line_id"],
                    payload.task_id,
                    ctx.operation_id,
                    (),
                    tuple(withdrawn),
                ),
            )
            if withdrawn:
                await self.roller.rack_dispatch.note_facts_changed(
                    ctx.session,
                    job_ids=tuple(
                        j.id
                        for j in jobs
                        if j.origin.task_id == payload.task_id
                        and j.origin.rack_id in {f.rack_id for f in withdrawn}
                    ),
                )
        await self.repository.save_input(ctx, payload, applied=True)
        return Accepted()

    async def prepare_next(
        self, session: AsyncSession, *, work_line_id: int, now_ms: int, locked: bool = False
    ) -> str | None:
        line = (
            await session.get(WorkLine, work_line_id)
            if locked
            else await self.repository.lock_line(session, work_line_id)
        )
        prepared = await prepare_next(
            session,
            self.repository.tables["task"],
            line=line,
            owner_domain="smt_manual",
            now_ms=now_ms,
            wms=self.capabilities.wms,
        )
        if prepared is None:
            return None
        payload, operation_id, message_id = prepared
        await session.execute(
            self.repository.tables["request"]
            .insert()
            .values(
                kind="PREPARE",
                operation="sorting.task.prepare@v1",
                operation_id=operation_id,
                task_id=payload.task_id,
                work_line_id=line.id,
                message_id=message_id,
                request_snapshot=payload.model_dump(mode="json"),
            )
        )
        await self.repository.save_task(
            session,
            payload.task_id,
            prepare_operation_id=operation_id,
            prepare_message_id=message_id,
        )
        return payload.task_id

    async def reconcile_completion(
        self,
        session: AsyncSession,
        *,
        task_id: str,
        operation_id: str,
        response_timestamp: int,
        decision_data: dict,
        evidence_ref: str,
    ) -> bool:
        """Attach an operator-verified WMS decision to the exact original request."""
        if type(response_timestamp) is not int or not 0 <= response_timestamp < 2**63:
            return False
        if not evidence_ref.strip():
            return False
        await self.repository.original_dispatch_task(session, self.roller, task_id)
        task = await self.repository.task(session, task_id)
        if task is None or task["status"] not in {"PREPARING", "EXECUTING"}:
            return False
        original = await self.repository.confirmation(session, task)
        if (
            original is None
            or original["operation_id"] != operation_id
            or original["state"] != "CONFLICT"
            or original["decision_code"]
            not in {
                "COMPLETION_DELIVERY_TERMINAL",
                "INVALID_COMPLETION_DECISION",
            }
            or original["request_snapshot"]
            != dict(task_id=task_id, last_applied_plan_revision=original["plan_revision"])
            or original["response"] is None
        ):
            return False
        try:
            decision = CompletionDecision.parse(200, "DECIDED", decision_data)
        except ValueError:
            return False
        if (
            decision.result == "PLAN_REVISION_STALE"
            and decision.current_plan_revision <= original["plan_revision"]
        ):
            return False
        table = self.repository.tables["request"]
        await session.execute(
            table.update()
            .where(table.c.operation == original["operation"], table.c.operation_id == operation_id)
            .values(
                state="REQUESTED",
                decision_code=None,
                response=dict(
                    code="DECIDED",
                    timestamp=response_timestamp,
                    data=decision_data,
                    reconciliation=dict(
                        evidence_ref=evidence_ref, original_response=original["response"]
                    ),
                ),
            )
        )
        return True

    async def advance_task(
        self, session: AsyncSession, *, task_id: str, locked: bool = False
    ) -> str:
        """Consume original prepare/confirmation in the caller's independent transaction."""
        if not locked:
            await self.repository.original_dispatch_task(session, self.roller, task_id)
        task = await self.repository.task(session, task_id)
        if task is None:
            return "NOT_FOUND"
        if task["status"] not in {"PREPARING", "EXECUTING", "CANCELLED"}:
            return task["status"]
        if task["status"] == "CANCELLED" and not task["pending"]:
            return task["status"]
        cancelled = task["status"] == "CANCELLED"
        now_ms = unix_ms(self.capabilities.wms.clock())
        if not task["prepare_accepted"]:
            if not task["prepare_message_id"]:
                return task["status"]
            requests = self.repository.tables["request"]
            original_prepare = (
                (
                    await session.execute(
                        select(requests).where(
                            requests.c.kind == "PREPARE",
                            requests.c.operation_id == task["prepare_operation_id"],
                            requests.c.task_id == task_id,
                            requests.c.work_line_id == task["work_line_id"],
                            requests.c.message_id == task["prepare_message_id"],
                        )
                    )
                )
                .mappings()
                .one_or_none()
            )
            if original_prepare is None or (cancelled and original_prepare["state"] != "REQUESTED"):
                return task["status"]
            result = await self.capabilities.wms.get_result(
                session,
                message_id=original_prepare["message_id"],
                operation="sorting.task.prepare@v1",
                operation_id=task["prepare_operation_id"],
                stopped_reason="TASK_CANCELLED" if cancelled else None,
            )
            try:
                if result.availability != "FOUND" or result.response_state != "VALID":
                    raise ValueError("original prepare response unavailable")
                PrepareAccepted.parse(
                    result.http_status, result.response_code, result.response_data
                )
            except ValueError:
                if cancelled and result.delivery_terminal and not result.awaiting_stopped_response:
                    await session.execute(
                        requests.update()
                        .where(
                            requests.c.kind == "PREPARE",
                            requests.c.operation_id == original_prepare["operation_id"],
                            requests.c.task_id == task_id,
                        )
                        .values(
                            state="CONFLICT",
                            decision_code="PREPARE_DELIVERY_TERMINAL",
                            saved_at_ms=now_ms,
                            response=dict(
                                code=result.response_code,
                                timestamp=result.response_timestamp,
                                data=result.response_data,
                                delivery_status=result.delivery_status,
                                fail_reason=result.fail_reason,
                            ),
                        )
                    )
                return task["status"]
            await self.repository.save_task(
                session,
                task_id,
                prepare_accepted=True,
                prepare_response_timestamp=result.response_timestamp,
                prepare_accepted_at_ms=now_ms,
            )
            requests = self.repository.tables["request"]
            await session.execute(
                requests.update()
                .where(
                    requests.c.kind == "PREPARE",
                    requests.c.operation_id == task["prepare_operation_id"],
                    requests.c.task_id == task_id,
                    requests.c.work_line_id == task["work_line_id"],
                )
                .values(
                    state="CONSUMED",
                    decision_code="ACCEPTED",
                    saved_at_ms=now_ms,
                    response=dict(
                        code=result.response_code,
                        timestamp=result.response_timestamp,
                        data=result.response_data,
                        **(
                            {"late_response_record_id": result.late_response_record_id}
                            if result.late_response_record_id
                            else {}
                        ),
                    ),
                )
            )
            task = await self.repository.task(session, task_id)
        confirmation = await self.repository.confirmation(session, task)
        if task["confirmation_operation_id"] is not None and confirmation is None:
            return task["status"]
        ready, basis = (
            (False, {}) if cancelled else await self._completion_basis(session, task, now_ms)
        )
        table = self.repository.tables["request"]
        if confirmation is not None and (
            confirmation["state"] == "REQUESTED"
            or (
                confirmation["state"] == "CONFLICT"
                and confirmation["decision_code"] == "COMPLETED"
                and ready
                and basis == confirmation["basis"]
                and any(
                    p.late_arrival == "HANDED_OFF"
                    for p in await self.roller.get_supply_progress(
                        session, work_line_id=task["work_line_id"], task_id=task_id
                    )
                )
            )
        ):
            response = confirmation["response"]
            result = None
            reason = None
            received_decision = response is not None
            http_status = 200
            if response is None:
                result = await self.capabilities.wms.get_result(
                    session,
                    message_id=confirmation["message_id"],
                    operation="sorting.task.completion_confirm@v1",
                    operation_id=confirmation["operation_id"],
                    stopped_reason="TASK_CANCELLED" if cancelled else None,
                )
                if (
                    result.availability != "FOUND"
                    or result.response_state != "VALID"
                    or result.response_timestamp is None
                ):
                    if not result.delivery_terminal or result.awaiting_stopped_response:
                        return task["status"]
                    reason = "COMPLETION_DELIVERY_TERMINAL"
                http_status = result.http_status
                response = dict(
                    code=result.response_code,
                    timestamp=result.response_timestamp,
                    data=result.response_data,
                    **(
                        {"late_response_record_id": result.late_response_record_id}
                        if result.late_response_record_id
                        else {}
                    ),
                )
                received_decision = result.response_data is not None
            if reason is None:
                try:
                    decision = CompletionDecision.parse(
                        http_status, response["code"], response["data"]
                    )
                    if (
                        decision.result == "PLAN_REVISION_STALE"
                        and decision.current_plan_revision <= confirmation["plan_revision"]
                    ):
                        raise ValueError("STALE must exceed the original requested revision")
                except ValueError:
                    if not cancelled and (result is None or not result.delivery_terminal):
                        return task["status"]
                    reason = (
                        "INVALID_COMPLETION_DECISION"
                        if cancelled
                        else (
                            "INVALID_COMPLETION_DECISION"
                            if (http_status, result.response_code) == (200, "DECIDED")
                            else "COMPLETION_DELIVERY_TERMINAL"
                        )
                    )
            if reason is not None:
                await session.execute(
                    table.update()
                    .where(
                        table.c.kind == "COMPLETION_CONFIRM",
                        table.c.operation_id == confirmation["operation_id"],
                        table.c.task_id == task_id,
                    )
                    .values(
                        state="CONSUMED" if cancelled and received_decision else "CONFLICT",
                        decision_code=reason,
                        saved_at_ms=now_ms,
                        response={
                            **response,
                            "http_status": http_status,
                            **(
                                {
                                    "delivery_status": result.delivery_status,
                                    "delivery_uncertain": result.delivery_uncertain,
                                    "fail_reason": result.fail_reason,
                                    "response_state": result.response_state,
                                }
                                if result is not None
                                else {}
                            ),
                        },
                    )
                )
                if cancelled and received_decision:
                    await self.repository.save_task(session, task_id, pending=False)
                return task["status"]
            state = decision.result
            notices = self.repository.tables["input"]
            if (
                state == "COMPLETED"
                and not cancelled
                and (
                    (not ready and basis == confirmation["basis"])
                    or await session.scalar(
                        select(notices.c.operation_id)
                        .where(
                            notices.c.task_id == task_id,
                            notices.c.operation == BIN_COMPLETION_OPERATION,
                            notices.c.state == "PENDING",
                        )
                        .limit(1)
                    )
                )
            ):
                if confirmation["response"] is None:
                    await session.execute(
                        table.update()
                        .where(
                            table.c.kind == "COMPLETION_CONFIRM",
                            table.c.operation_id == confirmation["operation_id"],
                            table.c.task_id == task_id,
                        )
                        .values(response=response)
                    )
                return task["status"]
            if state == "COMPLETED" and (
                not cancelled and (not ready or basis != confirmation["basis"])
            ):
                state = "CONFLICT"
            await session.execute(
                table.update()
                .where(
                    table.c.kind == "COMPLETION_CONFIRM",
                    table.c.operation_id == confirmation["operation_id"],
                    table.c.task_id == task_id,
                )
                .values(
                    state="CONFLICT"
                    if state == "CONFLICT"
                    else "WAITING"
                    if state == "BUSINESS_IN_PROGRESS" and not cancelled
                    else "CONSUMED",
                    decision_code=decision.result,
                    saved_at_ms=now_ms,
                    response=response,
                    due_at_ms=now_ms + decision.retry_after_ms
                    if state == "BUSINESS_IN_PROGRESS" and not cancelled
                    else None,
                )
            )
            if cancelled:
                await self.repository.save_task(session, task_id, pending=False)
            if state == "COMPLETED" and not cancelled:
                await self.repository.save_task(
                    session, task_id, status="COMPLETED", closed_at_ms=now_ms
                )
                await self.repository.stop_bin_scheduling(session, task_id)
                await self.roller.close_scope(
                    session,
                    ScopeRef(self.roller.context.domain, "TASK", task_id),
                    reason="TASK_COMPLETED",
                )
                return "COMPLETED"
            confirmation = await self.repository.confirmation(session, task)
        if not ready:
            return task["status"]
        if confirmation is not None:
            if (
                confirmation["state"] in {"REQUESTED", "CONFLICT"}
                or confirmation["decision_code"] == "COMPLETED"
            ):
                return task["status"]
            if (
                confirmation["decision_code"] == "PLAN_REVISION_STALE"
                and task["plan_revision"]
                < confirmation["response"]["data"]["current_plan_revision"]
                and not cancelled
            ):
                return task["status"]
            if (
                confirmation["decision_code"] == "BUSINESS_IN_PROGRESS"
                and confirmation["due_at_ms"] is not None
                and now_ms < confirmation["due_at_ms"]
                and basis == confirmation["basis"]
            ):
                return task["status"]
        operation_id = str(uuid7())
        message = await self.capabilities.wms.send(
            session,
            CompletionConfirm(task_id=task_id, last_applied_plan_revision=task["plan_revision"]),
            operation_id=operation_id,
            scope=ScopeRef(self.roller.context.domain, "TASK", task_id),
        )
        await session.execute(
            table.insert().values(
                kind="COMPLETION_CONFIRM",
                operation="sorting.task.completion_confirm@v1",
                operation_id=operation_id,
                task_id=task_id,
                work_line_id=task["work_line_id"],
                message_id=message.message_id,
                request_snapshot=dict(
                    task_id=task_id, last_applied_plan_revision=task["plan_revision"]
                ),
                previous_operation_id=task["confirmation_operation_id"],
                plan_revision=task["plan_revision"],
                basis=basis,
            )
        )
        await self.repository.save_task(session, task_id, confirmation_operation_id=operation_id)
        return task["status"]

    async def _completion_basis(
        self, session: AsyncSession, task: RowMapping, now_ms: int
    ) -> tuple[bool, dict]:
        tables = self.repository.tables
        if await self.repository.has_pending_plan(session, task["task_id"]):
            return False, {}
        if task["plan_revision"] == 0 and (
            self.first_plan_wait_ms is None
            or task["prepare_accepted_at_ms"] is None
            or now_ms < task["prepare_accepted_at_ms"] + self.first_plan_wait_ms
        ):
            return False, {}
        members = (
            (
                await session.execute(
                    select(tables["member"])
                    .where(tables["member"].c.task_id == task["task_id"])
                    .order_by(tables["member"].c.rack_assignment_id)
                )
            )
            .mappings()
            .all()
        )
        all_progress = await self.roller.get_supply_progress(
            session, work_line_id=task["work_line_id"], task_id=task["task_id"]
        )
        supply_members = {
            SourceFaceRef(m["plan_revision"], m["rack_id"], m["rack_face"]): m
            for m in members
            if m["kind"] == "BIN"
        }
        if (
            len(all_progress) != len(supply_members)
            or {p.source for p in all_progress} != supply_members.keys()
        ):
            return False, {}
        if any(
            p.task_id != task["task_id"]
            or not p.original_ids
            or p.pending
            or (not p.feed_complete and supply_members[p.source]["status"] != "CANCELLED")
            for p in all_progress
        ):
            return False, {}
        if any(
            (m["status"] == "CANCELLED" and not m["cancelled_operation_id"])
            or (
                m["kind"] == "DIRECT"
                and m["status"] not in {"COMPLETED", "CANCELLED", "SUPERSEDED"}
            )
            for m in members
        ):
            return False, {}
        # Never-admitted HOLD is scan evidence, not an accepted work obligation.
        bins = (
            (
                await session.execute(
                    select(tables["manual_bin"])
                    .where(
                        tables["manual_bin"].c.task_id == task["task_id"],
                        or_(
                            tables["manual_bin"].c.state != "HOLD",
                            tables["manual_bin"].c.admission_operation_id.is_not(None),
                        ),
                    )
                    .order_by(tables["manual_bin"].c.arrival_id)
                )
            )
            .mappings()
            .all()
        )
        cancellations = {}
        cancellation_ids = {
            m["cancelled_operation_id"]
            for m in supply_members.values()
            if m["status"] == "CANCELLED"
        }
        if cancellation_ids:
            inputs = tables["input"]
            records = {
                row["operation_id"]: row
                for row in (
                    await session.execute(
                        select(inputs).where(
                            inputs.c.task_id == task["task_id"],
                            inputs.c.work_line_id == task["work_line_id"],
                            inputs.c.operation == "sorting.task.cancel@v1",
                            inputs.c.operation_id.in_(cancellation_ids),
                            inputs.c.state == "APPLIED",
                        )
                    )
                ).mappings()
            }
            for source, member in supply_members.items():
                record = records.get(member["cancelled_operation_id"])
                if (
                    member["status"] == "CANCELLED"
                    and record
                    and record["payload"]["cancel_scope"] == "PLAN_MEMBERS"
                    and any(
                        rack["plan_revision"] == member["plan_revision"]
                        and rack["rack_id"] == member["rack_id"]
                        and member["rack_face"] in rack["rack_face"]
                        for rack in record["payload"]["bin_source_racks"] or ()
                    )
                ):
                    cancellations[source] = (record["operation_id"], record["timestamp"])
        bypasses = await supply_bypass_evidence(
            self.roller,
            session,
            work_line_id=task["work_line_id"],
            task_id=task["task_id"],
            progress=all_progress,
            production_codes=(b["bin_code"] for b in bins),
            cancellations=cancellations,
        )
        if bypasses is None:
            return False, {}
        faces = self.roller.repository(task["work_line_id"]).tables["face_work"]
        if await session.scalar(
            select(faces.c.id)
            .where(
                faces.c.scope_id == task["task_id"],
                faces.c.purpose == "SUPPLY",
                faces.c.closed_at.is_(None),
                or_(
                    faces.c.current_transport_task_id.is_not(None),
                    faces.c.phase.in_(("FEED_MOVE", "RETURN_MOVE")),
                ),
            )
            .limit(1)
        ):
            return False, {}
        for work in bins:
            if not await self.repository.bin_release_evidence(session, self.roller, work):
                return False, {}
        inputs = tables["input"]
        if await session.scalar(
            select(inputs.c.operation_id)
            .where(
                inputs.c.task_id == task["task_id"],
                or_(
                    (inputs.c.operation == BIN_COMPLETION_OPERATION)
                    & inputs.c.state.in_(("PENDING", "REVIEW")),
                    inputs.c.operation.in_(RACK_COMPLETION_OPERATIONS)
                    & (inputs.c.state == "PENDING"),
                ),
            )
            .limit(1)
        ):
            return False, {}
        if await self.manual_racks.has_report_obligations(session, task_id=task["task_id"]):
            return False, {}
        if not await self._rack_completion_ready(session, task, members):
            return False, {}
        # Only business progress belongs here; tail release Results and duplicate receipts do not.
        basis = dict(
            plan_revision=task["plan_revision"],
            members=[
                [m["rack_assignment_id"], m["status"], m["cancelled_operation_id"]] for m in members
            ],
            arrivals=[
                [b["arrival_id"], b["command_code"], b["completed_operation_id"]] for b in bins
            ],
        )
        if bypasses:
            basis["supply_bypasses"] = bypasses
        # A saved COMPLETED can still apply to this same basis after the original rack handoff.
        return not any(p.late_arrival == "PENDING" for p in all_progress), basis

    async def _rack_completion_ready(
        self, session: AsyncSession, task: RowMapping, members: Sequence[RowMapping]
    ) -> bool:
        from .manual_rack_flow import MANUAL_SOURCES

        jobs = await self.roller.rack_dispatch.jobs(
            session,
            work_line_id=task["work_line_id"],
            source_kinds=MANUAL_SOURCES,
            task_id=task["task_id"],
        )
        target_required = (
            task["business_type"] == "outbound"
            and task["target_rack"]
            and not any(m["kind"] == "BIN" for m in members)
        )
        target_ready = not target_required
        target = (
            await self.manual_racks.original_target_plan(session, task)
            if task["target_rack"]
            else None
        )
        for job in jobs:
            if job.review_reason in {"POSITION_CONFLICT", "OTHER_POSITION_CONFLICT"}:
                return False
            transfer = job.origin.source_kind == "MANUAL_TRANSFER"
            for action in job.actions:
                if action.kind not in ("ENTER", "ROTATE"):
                    continue
                result = await self.roller.rack_dispatch.final_result(
                    session, job_id=job.id, action_id=action.id
                )
                outcome = result.outcome if result else None
                associated = [m for m in members if m["rack_work_id"] == job.id]
                if (
                    action.kind == "ENTER"
                    and job.state == "NOT_ARRIVED"
                    and (job.closure_basis or {}).get("responsibility_release", {}).get("kind")
                    == "SUBMIT_REJECTION"
                    and associated
                    and all(
                        m["status"] == "CANCELLED" and m["cancelled_operation_id"]
                        for m in associated
                    )
                ):
                    continue
                if transfer and not target_required:
                    if action.kind == "ENTER" and outcome and outcome["status"] == "CANCELLED":
                        return False
                    continue
                if not (
                    result
                    and outcome
                    and not result.has_pending_outcome
                    and not outcome["position_unknown"]
                    and result.closure == "CLOSED"
                    and not (
                        result.position_observation
                        and result.position_observation["outcome_revision"]
                        > result.outcome_revision
                    )
                ):
                    return False
                if action.kind == "ENTER" and outcome["status"] == "CANCELLED":
                    associated = [m for m in members if m["rack_work_id"] == job.id]
                    if (
                        action.phase != "APPLIED"
                        or transfer
                        or not associated
                        or any(
                            m["status"] != "CANCELLED" or not m["cancelled_operation_id"]
                            for m in associated
                        )
                    ):
                        return False
                if (
                    transfer
                    and action.kind == "ENTER"
                    and target
                    and target["target_job_id"] == job.id
                    and target["target_action_id"] == action.id
                    and task["task_id"] == job.origin.source_ref
                ):
                    target_ready = (
                        outcome["status"] == "SUCCEEDED"
                        and action.phase == "APPLIED"
                        and outcome["final_position"]
                        == {"kind": "RACK_POSITION", "location_code": job.origin.point}
                        and outcome["arrival_face"] == task["target_rack"]["rack_face"]
                        and job.origin.rack_id == task["target_rack"]["rack_id"]
                    )
        return bool(target_ready)
