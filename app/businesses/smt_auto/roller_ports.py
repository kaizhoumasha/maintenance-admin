"""AUTO-owned production projection; direction requests and releases remain host work."""

from dataclasses import asdict
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.businesses._components.bin_roller.ports import (
    CurrentTask,
    Scan2Arrival,
    SourceFaceRef,
    SuccessorContext,
)
from app.businesses._components.rack_dispatch.contracts import Coverage, FactRef, PointRef
from app.core.clock import unix_ms
from app.core.strict_json import canonical_digest
from app.integrations.ecs_callback import EcsEventContext
from app.models import WorkLine

from ._execution_facts import accepted_prepare
from .models import AutoBinWork, AutoSupplyMember, AutoTask, AutoTaskInput, AutoTaskRequest


async def matching_arrival(roller, session, work):
    try:
        original = await roller.original_arrival(session, work.arrival_id)
    except ValueError:
        return False
    return (
        original.get("scope_kind") == ("TASK" if work.task_id is not None else "LINE")
        and original.get("task_id") == work.task_id
        and original.get("production_record_id") == work.arrival_id
        and (
            original["id"],
            original["work_line_id"],
            original["device_code"],
            original["raw_bin_code"],
            original["bin_code"],
            original["scanned_at"],
        )
        == (
            work.arrival_id,
            work.work_line_id,
            work.device_code,
            work.raw_bin_code,
            work.bin_code,
            work.scanned_at,
        )
    )


class RollerPorts:
    def __init__(self, *, work_plans=None, task_flow=None):
        self.work_plans = work_plans
        self.task_flow = task_flow
        self.roller = None

    @staticmethod
    def _active_tasks(work_line_id):
        return (
            select(AutoTask)
            .where(
                AutoTask.work_line_id == work_line_id,
                AutoTask.status.in_(("PREPARING", "EXECUTING")),
            )
            .order_by(AutoTask.task_id)
        )

    async def scan_owner_id(self, session, *, work_line_id):
        return await session.scalar(
            self._active_tasks(work_line_id).with_only_columns(AutoTask.task_id)
        )

    async def read_current_task(self, session: AsyncSession, *, work_line_id: int) -> CurrentTask:
        task = await session.scalar(self._active_tasks(work_line_id))
        return await self._current_task(session, work_line_id, task)

    async def _current_task(self, session, work_line_id, task):
        line = await session.get(WorkLine, work_line_id, populate_existing=True)
        valid = bool(
            task
            and line
            and line.is_enabled
            and line.business_code == "smt_auto"
            and line.line_code == task.workline_code
            and await self.prepared(session, task)
        )
        return CurrentTask(task.task_id if task else None, valid)

    @staticmethod
    async def prepared(session, task):
        if task.prepare_accepted_at_ms is None:
            return False
        preparations = tuple(
            await session.scalars(
                select(AutoTaskRequest).where(
                    AutoTaskRequest.task_id == task.task_id, AutoTaskRequest.purpose == "PREPARE"
                )
            )
        )
        return accepted_prepare(task, preparations)

    async def resolve_scan2_task(self, session: AsyncSession, *, work_line_id: int) -> CurrentTask:
        task = await session.scalar(self._active_tasks(work_line_id).with_for_update())
        return await self._current_task(session, work_line_id, task)

    async def read_successor(self, session: AsyncSession, *, work_line_id: int) -> SuccessorContext:
        current = await self.read_current_task(session, work_line_id=work_line_id)
        if current.task_id:
            preparations = tuple(
                await session.scalars(
                    select(AutoTaskRequest).where(
                        AutoTaskRequest.task_id == current.task_id,
                        AutoTaskRequest.purpose == "PREPARE",
                    )
                )
            )
            prepare = preparations[0] if len(preparations) == 1 else None
            return SuccessorContext(
                "AVAILABLE" if current.is_valid else "CHECKING",
                {
                    "task_id": current.task_id,
                    "prepare_operation_id": prepare.operation_id if prepare else None,
                },
            )
        queued = tuple(
            await session.scalars(
                select(AutoTask.task_id)
                .where(AutoTask.work_line_id == work_line_id, AutoTask.status == "QUEUED")
                .order_by(AutoTask.dispatch_sequence, AutoTask.issued_timestamp, AutoTask.task_id)
            )
        )
        return SuccessorContext(
            "CHECKING" if queued else "UNKNOWN", {"queued_task_ids": list(queued)}
        )

    async def read_supply_order(
        self, session: AsyncSession, *, work_line_id: int, task_id: str
    ) -> tuple[SourceFaceRef, ...]:
        rows = await session.scalars(
            select(AutoSupplyMember)
            .join(AutoTask, AutoTask.task_id == AutoSupplyMember.task_id)
            .where(AutoTask.work_line_id == work_line_id, AutoTask.task_id == task_id)
            .order_by(
                AutoSupplyMember.plan_revision,
                AutoSupplyMember.rack_array_index,
                AutoSupplyMember.face_array_index,
                AutoSupplyMember.id,
            )
        )
        return tuple(SourceFaceRef(row.plan_revision, row.rack_id, row.rack_face) for row in rows)

    async def read_task_coverage(
        self, session: AsyncSession, *, point: PointRef, task_id: str
    ) -> Coverage | None:
        task = await session.get(AutoTask, task_id, populate_existing=True)
        if (
            point.owner_domain != "smt_auto"
            or task is None
            or task.work_line_id != point.work_line_id
        ):
            return None
        inputs = tuple(
            await session.scalars(
                select(AutoTaskInput)
                .where(AutoTaskInput.task_id == task_id)
                .order_by(AutoTaskInput.id)
            )
        )
        return Coverage(
            "task_inputs",
            (
                "smt_auto",
                str(point.work_line_id),
                point.job_id,
                point.rack_id,
                point.point,
                task_id,
            ),
            FactRef("task", (task_id,), (str(task.plan_revision), task.status)),
            tuple(
                FactRef(
                    "task_input",
                    (str(row.id), row.operation_id),
                    (row.disposition, str(row.applied_plan_revision), row.effective_digest),
                )
                for row in inputs
            ),
        )

    async def confirmation_pending(self, session, *, task_id):
        requests = tuple(
            await session.scalars(
                select(AutoTaskRequest)
                .where(AutoTaskRequest.task_id == task_id, AutoTaskRequest.purpose == "COMPLETION")
                .order_by(AutoTaskRequest.id)
            )
        )
        if any(request.unresolved for request in requests):
            return True
        if not requests:
            return False
        decision = requests[-1].completion_result or {}
        task = await session.get(AutoTask, task_id)
        return decision.get("result") == "PLAN_REVISION_STALE" and (
            task is None or task.plan_revision < decision["current_plan_revision"]
        )

    async def accept_inbound_batch(
        self, session, *, task_id, work_line_id, source, operation_id, members
    ):
        """Claim one validated BinRoller manifest under its exact supply assignment."""
        task = await session.get(AutoTask, task_id)
        if task is None or task.work_line_id != work_line_id or task.status != "EXECUTING":
            return False
        rack = await session.scalar(
            select(AutoSupplyMember)
            .where(
                AutoSupplyMember.task_id == task_id,
                AutoSupplyMember.plan_revision == source.plan_revision,
                AutoSupplyMember.rack_id == source.rack_id,
                AutoSupplyMember.rack_face == source.rack_face,
            )
            .with_for_update()
        )
        if not rack or rack.cancelled_at_ms is not None:
            return False
        if any(
            (m["source_locator"]["rack_id"], m["source_locator"]["rack_face"])
            != (source.rack_id, source.rack_face)
            for m in members
        ):
            return False
        existing = list(
            await session.scalars(
                select(AutoBinWork)
                .where(
                    AutoBinWork.task_id == task_id,
                    AutoBinWork.inbound_batch_operation_id == operation_id,
                )
                .order_by(AutoBinWork.id)
            )
        )
        if existing:
            return (
                all(row.sorting_rack_id == rack.id for row in existing)
                and [row.inbound_snapshot for row in existing] == members
            )
        conflict = await session.scalar(
            select(AutoBinWork.id)
            .where(
                AutoBinWork.task_id == task_id,
                AutoBinWork.plan_revision == source.plan_revision,
                AutoBinWork.bin_code.in_([m["bin_code"] for m in members]),
                AutoBinWork.association == "TASK",
                AutoBinWork.production_hold_reason.is_(None),
            )
            .limit(1)
        )
        if conflict is not None:
            rack.status = "REVIEW"
            return False
        rack.status, rack.arrival_state = "ACTIVE", "ARRIVED"
        for member in members:
            session.add(
                AutoBinWork(
                    task_id=task_id,
                    work_line_id=work_line_id,
                    workline_code=task.workline_code,
                    task_type=task.task_type,
                    business_type=task.business_type,
                    association="TASK",
                    plan_revision=rack.plan_revision,
                    sorting_rack_id=rack.id,
                    origin_kind="RACK_BATCH",
                    bin_code=member["bin_code"],
                    bin_location=member["source_locator"]["slot_id"],
                    inbound_batch_operation_id=operation_id,
                    inbound_snapshot=member,
                    bin_member_ref=canonical_digest([operation_id, member]),
                    pending=False,
                )
            )
        await session.flush()
        return True

    async def withdraw_unfed_batch(
        self, session, *, task_id, work_line_id, source, operation_id, members
    ):
        """Retire only observations tied to an unstarted, explicitly withdrawn batch."""
        member = aliased(AutoBinWork)
        rows = await session.execute(
            select(AutoBinWork, member, AutoSupplyMember)
            .join(
                member, AutoBinWork.exception_basis["pending_member_id"].as_integer() == member.id
            )
            .join(AutoSupplyMember, member.sorting_rack_id == AutoSupplyMember.id)
            .where(
                AutoBinWork.task_id == task_id,
                AutoBinWork.work_line_id == work_line_id,
                AutoBinWork.status == "REVIEW",
                AutoBinWork.production_hold_reason == "UNRESOLVED_BATCH",
                AutoBinWork.release_command_code.is_(None),
                AutoBinWork.bin_code == member.bin_code,
                member.task_id == task_id,
                member.work_line_id == work_line_id,
                member.plan_revision == source.plan_revision,
                member.inbound_batch_operation_id == operation_id,
                member.status == "CANCELLED",
                member.arrival_id.is_(None),
                member.release_command_code.is_(None),
                AutoSupplyMember.task_id == task_id,
                AutoSupplyMember.plan_revision == source.plan_revision,
                AutoSupplyMember.rack_id == source.rack_id,
                AutoSupplyMember.rack_face == source.rack_face,
                AutoSupplyMember.withdrawn_by_input_id.is_not(None),
            )
            .order_by(AutoBinWork.id)
            .with_for_update(of=AutoBinWork, nowait=True)
        )
        manifest = {item["bin_code"]: item for item in members}
        for early, original, rack in rows:
            basis = original.cancel_basis or {}
            if (
                basis.get("kind") == "PLAN_MEMBERS"
                and basis.get("input_id") == rack.withdrawn_by_input_id
                and original.bin_code in manifest
                and original.inbound_snapshot == manifest[original.bin_code]
            ):
                early.status, early.production_hold_reason = "SUPERSEDED", None
                early.exception_basis = {
                    **early.exception_basis,
                    "withdrawn_by_input_id": rack.withdrawn_by_input_id,
                }

    async def _authorized(self, session, work):
        return self.roller is not None and await self.roller.feed_authorized(
            session,
            work_line_id=work.work_line_id,
            task_id=work.task_id,
            revision=work.plan_revision,
            operation_id=work.inbound_batch_operation_id,
            member=work.inbound_snapshot,
        )

    async def is_early_scan(self, session, *, task_id, arrival_id):
        """Let original_scan2_visit handle adjacent and interleaved early scans alike."""
        return (
            await session.scalar(
                select(AutoBinWork.id).where(
                    AutoBinWork.task_id == task_id,
                    AutoBinWork.arrival_id == arrival_id,
                    AutoBinWork.status == "REVIEW",
                    AutoBinWork.production_hold_reason == "UNRESOLVED_BATCH",
                    AutoBinWork.release_command_code.is_(None),
                    AutoBinWork.exception_basis["pending_member_id"].as_integer().is_not(None),
                )
            )
            is not None
        )

    @staticmethod
    def _latest_scan(early):
        return early.exception_basis.get("latest_scanned_at", early.scanned_at)

    @staticmethod
    async def _withdrawal_matches(session, member):
        basis = member.cancel_basis or {}
        rack = await session.get(AutoSupplyMember, member.sorting_rack_id)
        return (
            member.cancelled_at_ms is not None
            and member.release_command_code is None
            and basis.get("kind") == "PLAN_MEMBERS"
            and rack is not None
            and rack.task_id == member.task_id
            and rack.plan_revision == member.plan_revision
            and rack.withdrawn_by_input_id is not None
            and rack.withdrawn_by_input_id == basis.get("input_id")
        )

    async def original_scan2_visit(
        self, session, *, task_id, work_line_id, bin_code, device_code, scanned_at
    ):
        # A later plan for another face does not create a new visit. Only
        # an authorized reassignment of this BIN supersedes its prior passage.
        rows = await session.scalars(
            select(AutoBinWork)
            .where(
                AutoBinWork.task_id == task_id,
                AutoBinWork.bin_code == bin_code,
                AutoBinWork.association == "TASK",
                AutoBinWork.work_line_id == work_line_id,
                AutoBinWork.status.in_(("PENDING", "CANCELLED", "COMPLETED", "AT_SCAN2"))
                | (
                    (AutoBinWork.status == "REVIEW")
                    & (AutoBinWork.production_hold_reason == "UNRESOLVED_BATCH")
                    & (AutoBinWork.device_code == device_code)
                    & (AutoBinWork.raw_bin_code == f"{bin_code}-C")
                    & AutoBinWork.release_command_code.is_(None)
                ),
            )
            .order_by(AutoBinWork.plan_revision.desc(), AutoBinWork.id.desc())
        )
        # The normal first visit is authorized once in accept_scan2.
        visits = rows.all()
        candidates = [row for row in visits if row.status != "REVIEW"]
        unarrived = {
            row.id: row
            for row in candidates
            if row.status in ("PENDING", "CANCELLED")
            and row.arrival_id is None
            and row.origin_kind == "RACK_BATCH"
        }
        for early in visits:
            if early.status != "REVIEW":
                continue
            member = unarrived.get((early.exception_basis or {}).get("pending_member_id"))
            if member is None:
                continue
            if scanned_at <= self._latest_scan(early):
                return early.arrival_id
            # An older unserved assignment cannot absorb a new authorized visit.
            # accept_scan2 still requires exactly one authorized member.
            for other in unarrived.values():
                if other.plan_revision > member.plan_revision and await self._authorized(
                    session, other
                ):
                    return None
            if member.status == "CANCELLED" and not await self._withdrawal_matches(session, member):
                return early.arrival_id
            if not await self._authorized(session, member):
                # Preserve the first scan and its passage as original evidence.
                early.exception_basis = {**early.exception_basis, "latest_scanned_at": scanned_at}
                return early.arrival_id
        if not any(row.arrival_id is not None for row in candidates):
            return None
        for row in candidates:
            if row.arrival_id is not None:
                return row.arrival_id
            if row.origin_kind == "RACK_BATCH" and await self._authorized(session, row):
                return None
        return None

    async def accept_scan2(self, ctx: EcsEventContext, arrival: Scan2Arrival) -> str:
        session = ctx.session
        original = await session.scalar(
            select(AutoBinWork).where(
                AutoBinWork.work_line_id == arrival.work_line_id,
                AutoBinWork.arrival_id == arrival.arrival_id,
            )
        )
        if original is not None:
            return original.arrival_id
        current = await self.read_current_task(session, work_line_id=arrival.work_line_id)
        task = await session.get(AutoTask, current.task_id) if current.task_id else None
        reason = None
        confirmation_id = None
        exception_basis = None
        member = None
        if task and current.is_valid and arrival.bin_code is not None:
            candidates = list(
                await session.scalars(
                    select(AutoBinWork)
                    .where(
                        AutoBinWork.task_id == task.task_id,
                        AutoBinWork.work_line_id == arrival.work_line_id,
                        AutoBinWork.bin_code == arrival.bin_code,
                        AutoBinWork.origin_kind == "RACK_BATCH",
                        AutoBinWork.status.in_(("PENDING", "CANCELLED")),
                        AutoBinWork.arrival_id.is_(None),
                    )
                    .order_by(AutoBinWork.plan_revision.desc(), AutoBinWork.id.desc())
                    .with_for_update()
                )
            )
            authorized = [row for row in candidates if await self._authorized(session, row)]
            if len(authorized) == 1:
                member = authorized[0]
            elif not candidates and arrival.raw_bin_code == f"{arrival.bin_code}-C":
                completed = await self.original_scan2_visit(
                    session,
                    task_id=task.task_id,
                    work_line_id=arrival.work_line_id,
                    bin_code=arrival.bin_code,
                    device_code=arrival.device_code,
                    scanned_at=arrival.scanned_at,
                )
                if completed is not None:
                    return completed
            if member is None and (
                candidates
                or await session.scalar(
                    select(AutoSupplyMember.id)
                    .where(AutoSupplyMember.task_id == task.task_id)
                    .limit(1)
                )
                is not None
            ):
                reason = "UNRESOLVED_BATCH"
                if len(candidates) == 1 and candidates[0].status == "PENDING":
                    exception_basis = {"pending_member_id": candidates[0].id}
        if arrival.bin_code is not None and member is None and reason is None:
            scope = (AutoBinWork.task_id == task.task_id,) if task and current.is_valid else ()
            originals = tuple(
                await session.scalars(
                    select(AutoBinWork)
                    .where(
                        *scope,
                        AutoBinWork.work_line_id == arrival.work_line_id,
                        AutoBinWork.bin_code == arrival.bin_code,
                        AutoBinWork.arrival_id.is_not(None),
                        AutoBinWork.status != "SUPERSEDED",
                        AutoBinWork.release_consumed_at_ms.is_(None),
                        AutoBinWork.cancelled_at_ms.is_(None),
                    )
                    .order_by(AutoBinWork.id)
                )
            )
            if originals:
                owners = {row.task_id for row in originals}
                exception_basis = {
                    "original_arrival_ids": [row.arrival_id for row in originals],
                    "observed_current_task_id": current.task_id,
                }
                task = (
                    await session.get(AutoTask, next(iter(owners)))
                    if len(owners) == 1 and None not in owners
                    else None
                )
                reason = "ORIGINAL_INPROCESS"
        if (
            arrival.bin_code is None
            or not arrival.raw_bin_code.endswith("-C")
            or type(arrival.scanned_at) is not int
            or not 0 <= arrival.scanned_at <= 9223372036854775807
        ):
            reason = "INVALID_SCAN"
        elif reason is not None:
            pass
        elif task is not None and not current.is_valid:
            reason = "CONTEXT_NOT_READY"
        elif task is not None:
            if await self.confirmation_pending(session, task_id=task.task_id):
                confirmation_id = await session.scalar(
                    select(AutoTaskRequest.operation_id).where(
                        AutoTaskRequest.task_id == task.task_id,
                        AutoTaskRequest.purpose == "COMPLETION",
                        AutoTaskRequest.unresolved,
                        AutoTaskRequest.requested_plan_revision == task.plan_revision,
                    )
                )
                if confirmation_id is None:
                    reason = "CONFIRMATION_PENDING"
        association = "TASK" if task else "EXCEPTION" if reason else "NO_TASK"
        if member is None or reason not in (None, "CONFIRMATION_PENDING"):
            member = AutoBinWork(
                task_id=task.task_id if task else None,
                work_line_id=arrival.work_line_id,
                workline_code=task.workline_code if task else None,
                task_type=task.task_type if task else None,
                plan_revision=task.plan_revision
                if task and reason in (None, "CONFIRMATION_PENDING")
                else None,
                business_type=task.business_type if task else None,
                association=association,
            )
            session.add(member)
        if member.origin_kind == "RACK_BATCH" and member.status in ("PENDING", "CANCELLED"):
            observations = await session.scalars(
                select(AutoBinWork)
                .where(
                    AutoBinWork.task_id == member.task_id,
                    AutoBinWork.work_line_id == arrival.work_line_id,
                    AutoBinWork.device_code == arrival.device_code,
                    AutoBinWork.raw_bin_code == arrival.raw_bin_code,
                    AutoBinWork.status == "REVIEW",
                    AutoBinWork.production_hold_reason == "UNRESOLVED_BATCH",
                    AutoBinWork.release_command_code.is_(None),
                    AutoBinWork.exception_basis["pending_member_id"].as_integer() == member.id,
                )
                .order_by(AutoBinWork.scanned_at.desc(), AutoBinWork.id.desc())
            )
            for early in observations:
                if self._latest_scan(early) >= arrival.scanned_at:
                    return early.arrival_id
                # Only resolve the observation. Its passage may still own a SCAN1 Result.
                early.status, early.production_hold_reason = "SUPERSEDED", None
                early.exception_basis = {
                    **early.exception_basis,
                    "superseded_by_arrival_id": arrival.arrival_id,
                }
        member.arrival_id = arrival.arrival_id
        member.raw_bin_code, member.bin_code = arrival.raw_bin_code, arrival.bin_code
        member.device_code, member.scanned_at = arrival.device_code, arrival.scanned_at
        member.arrival_snapshot = asdict(arrival)
        member.production_hold_reason, member.exception_basis = reason, exception_basis
        if member.cancelled_at_ms is not None:
            member.production_hold_reason = None
            await session.flush()
            return arrival.arrival_id
        member.confirmation_operation_id = confirmation_id
        member.pending = reason in (None, "CONFIRMATION_PENDING")
        member.status = "AT_SCAN2" if member.pending else "REVIEW"
        await session.flush()
        if self.work_plans is not None and association == "TASK" and reason is None:
            await self.work_plans.start_bin(
                session,
                work_line_id=arrival.work_line_id,
                arrival_id=arrival.arrival_id,
                task_id=task.task_id,
                now_ms=unix_ms(datetime.now(UTC)),
            )
        return arrival.arrival_id
