"""AUTO runtime and business-owned pending advancement."""

import asyncio
import logging
import random
from contextlib import asynccontextmanager, nullcontext
from time import perf_counter, time_ns

from sqlalchemy import ARRAY, String, cast, func, literal, or_, select, text
from sqlalchemy.exc import DBAPIError

from app.businesses._components.bin_roller.ports import RollerWorkRef
from app.businesses._components.bin_roller.service import ROLLER_SOURCES, BinRoller
from app.businesses._components.pending_snapshot import (
    PendingSnapshot,
    capture_pages,
    capture_query,
)
from app.businesses._components.rack_dispatch.service import RackDispatch
from app.businesses._components.sorting_task.queue import queue_head
from app.businesses._components.sorting_task.service import SortingTask
from app.core.clock import unix_ms
from app.diagnostics import log_exception
from app.integrations.ecs_command import CommandOwner
from app.models import WorkLine
from app.reliable.lifecycle import database_failure_code

from ._execution_facts import NeedsExceptionHandling, read_decision
from .inbound import PhysicalSettings
from .locking import WorkLineBusy, lock_line, lock_workline
from .models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoTask,
    AutoTaskRequest,
)
from .outbound_racks import OutboundRacks
from .periodic import external_wait
from .queue import QueueKey
from .rack_ports import AutoRackPorts
from .roller_ports import RollerPorts
from .source_flow import SourceFlow
from .task_flow import TaskFlow
from .task_service import AutoTaskService
from .transactions import AutoS1Transactions

logger = logging.getLogger(__name__)
RACK_SOURCES = ("AUTO_INBOUND_SOURCE", "AUTO_OUTBOUND_RETURN", "AUTO_OUTBOUND_TARGET")
INBOUND_DECISION_OPERATIONS = {
    "putaway.material.decide@v1",
    "putaway.source.empty_decide@v1",
}
INBOUND_REPORT_OPERATION = "putaway.material.movement_report@v1"
OUTBOUND_EMPTY_DECISION_OPERATION = "outbound.source.empty_decide@v1"
ROLLER_RECORDS = {
    "PASSAGE": "bin_passage",
    "SCAN2_RELEASE": "bin_passage",
    "RETURN": "bin_return",
    "FACE": "face_work",
    "DRAIN": "workline_state",
}
ROLLER_KINDS = (*ROLLER_RECORDS, "RACK_CYCLE")
PLATE_MODELS = {
    "INBOUND_PLATE": AutoInboundPlate,
    "INBOUND_REPORT": AutoInboundPlate,
    "OUTBOUND_PLATE": AutoOutboundPlate,
    "OUTBOUND_REPORT": AutoOutboundPlate,
}
_MAX_PARALLEL_TASKS = 4
_BUSY_RETRY_MIN_MS = 250
_BUSY_RETRY_MAX_MS = 750


def _busy_retry_delay_ms() -> int:
    return int(random.uniform(_BUSY_RETRY_MIN_MS, _BUSY_RETRY_MAX_MS))


class AutoTaskQueue:
    """Encapsulates queue eligibility and stable ordering for AUTO tasks."""

    def eligible(self, tasks, *, now_ms: int):
        return sorted(
            (
                task
                for task in tasks
                if getattr(task, "status", None) in (None, "QUEUED")
                and (task.not_before_ms is None or task.not_before_ms <= now_ms)
            ),
            key=lambda task: QueueKey(task.dispatch_sequence, task.issued_timestamp, task.task_id),
        )


class SmtAutoService(AutoTaskService):
    scoped_pending = True
    component_busy_hints = True

    def __init__(self, capabilities, *, worklines=()):
        from .inbound import Inbound
        from .outbound import Outbound

        self.capabilities = capabilities
        self.ports = RollerPorts()
        self.dispatch = RackDispatch("smt_auto", capabilities, task_admission=self)
        roller = BinRoller(
            CommandOwner("smt_auto"), capabilities, self.ports, rack_dispatch=self.dispatch
        )
        super().__init__(wms=capabilities.wms, roller=roller)
        physical = tuple(worklines)
        args = (capabilities.wms, capabilities.ecs, self.dispatch, roller)
        self.inbound = Inbound(*args, settings=physical)
        self.outbound = Outbound(*args, settings=physical)
        self.racks = AutoRackPorts(self.dispatch, inbound=self.inbound, outbound=self.outbound)
        self.work_plans = self.inbound.work_plans
        self.work_plans.roller = roller
        self.task_flow = TaskFlow(
            self.wms,
            roller=roller,
            dispatch=self.dispatch,
            work_plans=self.work_plans,
            inbound=self.inbound,
            outbound=self.outbound,
        )
        self.ports.task_flow = self.task_flow
        self.ports.roller = roller
        self.transactions = AutoS1Transactions(capabilities, service=self)
        self.components = {
            "sorting_task": SortingTask("smt_auto", self, task_table=AutoTask.__table__),
            "bin_roller": roller,
            "rack_dispatch": self.dispatch,
        }
        self.rack_flows = {}

    async def force_ng_and_resume(self, session, *, task_id, bin_work_id, operator, reason, now_ms):
        line_id = await session.scalar(
            select(AutoBinWork.work_line_id).where(
                AutoBinWork.id == bin_work_id, AutoBinWork.task_id == task_id
            )
        )
        if line_id is None:
            raise ValueError("未找到任务关联的料箱")
        await lock_line(session, self.dispatch, line_id, roller=self.roller, task_id=task_id)
        work = await session.get(AutoBinWork, bin_work_id, populate_existing=True)
        task = await session.get(AutoTask, task_id, populate_existing=True)
        if (
            not work
            or not task
            or work.task_id != task_id
            or work.association != "TASK"
            or task.work_line_id != line_id
            or work.work_line_id != line_id
            or task.business_type != "outbound"
            or work.business_type != "outbound"
        ):
            raise ValueError("料箱与任务不匹配")
        if work.release_command_code is None:
            current = await RollerPorts().read_current_task(session, work_line_id=line_id)
            if task.status != "EXECUTING" or not current.is_valid or current.task_id != task_id:
                raise ValueError("任务不在当前工作线执行")
        result = await self.outbound.force_ng_and_resume(
            session, work=work, operator=operator, reason=reason, now_ms=now_ms
        )
        if work.release_consumed_at_ms is not None:
            state = "RELEASED"
        else:
            state = await self.task_flow.start_release(
                session, work_line_id=line_id, arrival_id=work.arrival_id, now_ms=now_ms
            )
            if state != "RELEASING" or not work.release_command_code:
                raise ValueError("料箱当前不可释放")
        return dict(**result, release_state=state, release_command_code=work.release_command_code)

    async def allows_task_entry(self, session, *, work_line_id, task_id):
        current = await self.ports.read_current_task(session, work_line_id=work_line_id)
        return (
            current.is_valid
            and current.task_id == task_id
            and await self._configured(session, work_line_id)
        )

    async def _configured(self, session, work_line_id):
        line = await session.get(WorkLine, work_line_id, populate_existing=True)
        settings = PhysicalSettings.from_workline(line) if line else None
        if settings:
            self.inbound.settings[work_line_id] = settings
            self.outbound.settings[work_line_id] = settings
        return bool(
            settings
            and line
            and line.is_enabled
            and line.business_code == "smt_auto"
            and line.version == settings.work_line_version
        )

    async def advance(self, kind, record_id, *, now_ms=None, operation=None, timing=None):
        if now_ms is None:
            now_ms = unix_ms(self.wms.clock())
        return await self.transactions.advance(
            kind, record_id, now_ms=now_ms, operation=operation, timing=timing
        )

    def _pending(self, now_ms, *, include_future=False):
        task_due = or_(AutoTask.next_check_at_ms.is_(None), AutoTask.next_check_at_ms <= now_ms)
        bin_due = or_(
            AutoBinWork.next_check_at_ms.is_(None), AutoBinWork.next_check_at_ms <= now_ms
        )
        inbound_plate_due = or_(
            AutoInboundPlate.next_check_at_ms.is_(None), AutoInboundPlate.next_check_at_ms <= now_ms
        )
        outbound_plate_due = or_(
            AutoOutboundPlate.next_check_at_ms.is_(None),
            AutoOutboundPlate.next_check_at_ms <= now_ms,
        )
        if include_future:
            task_due = bin_due = inbound_plate_due = outbound_plate_due = True
        else:
            head = (
                queue_head(
                    AutoTask.__table__.alias(),
                    work_line_id=AutoTask.work_line_id,
                    workline_code=AutoTask.workline_code,
                    owner_domain="smt_auto",
                    now_ms=now_ms,
                )
                .correlate(AutoTask)
                .scalar_subquery()
            )
            task_due &= or_(AutoTask.status != "QUEUED", AutoTask.task_id == head)
        return {
            "TASK": select(AutoTask.task_id).where(
                task_due,
                or_(
                    AutoTask.status.in_(("QUEUED", "PREPARING", "EXECUTING")),
                    (AutoTask.status == "CANCELLED") & AutoTask.pending,
                    (AutoTask.status == "CANCELLED")
                    & select(AutoTaskRequest.id)
                    .where(
                        AutoTaskRequest.task_id == AutoTask.task_id,
                        AutoTaskRequest.unresolved,
                    )
                    .exists(),
                    (AutoTask.status == "CANCELLED")
                    & AutoTask.closed_at_ms.is_(None)
                    & select(AutoTaskRequest.id)
                    .where(
                        AutoTaskRequest.task_id == AutoTask.task_id,
                        AutoTaskRequest.purpose == "COMPLETION",
                        AutoTaskRequest.unresolved.is_(False),
                        AutoTaskRequest.completion_result["result"].as_string() == "COMPLETED",
                    )
                    .exists(),
                ),
            ),
            "BIN": select(AutoBinWork.id).where(AutoBinWork.pending, bin_due),
            "BIN_RELEASE_RESULT": select(AutoBinWork.id).where(
                AutoBinWork.release_command_code.is_not(None),
                AutoBinWork.release_consumed_at_ms.is_(None),
                bin_due,
            ),
            "OUTBOUND_FACE": select(AutoOutboundSourceMember.id).where(
                True
                if include_future
                else or_(
                    AutoOutboundSourceMember.next_check_at_ms.is_(None),
                    AutoOutboundSourceMember.next_check_at_ms <= now_ms,
                ),
                AutoOutboundSourceMember.arrived_at_ms.is_not(None),
                AutoOutboundSourceMember.terminal_basis.is_(None),
                or_(
                    AutoOutboundSourceMember.withdrawn_at_ms.is_(None),
                    select(AutoOutboundDecisionRound.id)
                    .where(
                        AutoOutboundDecisionRound.task_id == AutoOutboundSourceMember.task_id,
                        AutoOutboundDecisionRound.sorting_rack_id == AutoOutboundSourceMember.id,
                        AutoOutboundDecisionRound.purpose == "WORK_PLAN",
                        AutoOutboundDecisionRound.unresolved,
                    )
                    .exists(),
                ),
            ),
            "INBOUND_PLATE": select(AutoInboundPlate.id).where(
                AutoInboundPlate.pending, inbound_plate_due
            ),
            "OUTBOUND_PLATE": select(AutoOutboundPlate.id).where(
                AutoOutboundPlate.pending, outbound_plate_due
            ),
            "INBOUND_REPORT": select(AutoInboundPlate.id).where(
                inbound_plate_due,
                AutoInboundPlate.business_status != "REVIEW",
                AutoInboundPlate.report_message_id.is_not(None),
                AutoInboundPlate.report_consumed_at_ms.is_(None),
            ),
            "OUTBOUND_REPORT": select(AutoOutboundPlate.id).where(
                outbound_plate_due,
                AutoOutboundPlate.business_status != "REVIEW",
                AutoOutboundPlate.report_message_id.is_not(None),
                AutoOutboundPlate.report_consumed_at_ms.is_(None),
                AutoOutboundPlate.direct_obligations_closed_at_ms.is_(None),
            ),
        }

    @asynccontextmanager
    async def _pending_snapshot(self):
        async with self.capabilities.session_factory() as snapshot, snapshot.begin():
            if snapshot.get_bind().dialect.name == "postgresql":
                await snapshot.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                await snapshot.execute(text("SET TRANSACTION READ ONLY"))
            yield snapshot

    async def scan_pending(
        self,
        *,
        limit=100,
        operation=None,
        operation_id=None,
        notified_at_ms=None,
        discovery_guard=None,
        busy_hints=None,
    ):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("invalid pending page size")
        now_ms = unix_ms(self.wms.clock())
        if operation_id is not None:
            timing = {
                "trigger": "wms_result",
                "operation_id": operation_id,
                "queue_ms": time_ns() // 1_000_000 - notified_at_ms
                if notified_at_ms is not None
                else None,
                "preceding_count": 0,
                "preceding_ms": 0,
            }
            if operation in INBOUND_DECISION_OPERATIONS:
                kind = "INBOUND_DECISION"
            elif operation == INBOUND_REPORT_OPERATION:
                kind = "INBOUND_REPORT"
            else:
                kind = "OUTBOUND_DECISION"
            try:
                outcome = await self.advance(
                    kind, operation_id, now_ms=now_ms, operation=operation, timing=timing
                )
            except WorkLineBusy:
                await self._defer_busy(
                    kind, operation_id, unix_ms(self.wms.clock()), operation=operation
                )
                return 0
            if outcome is not None:
                return int(not isinstance(outcome, str))
        sweep_started = perf_counter()
        queries = self._pending(now_ms)
        total = 0
        preceding_ms = 0.0
        async with self.capabilities.session_factory() as claims:
            postgres = claims.get_bind().dialect.name == "postgresql"
            async for kind, ids in self._sweep_pages(queries, limit, discovery_guard):
                hints = busy_hints if kind not in queries else None
                if hints is not None:
                    ids = await hints.due(kind, ids)
                    if not ids:
                        continue
                started = perf_counter()
                groups = [ids]
                if postgres:
                    groups = await self._claimed_groups(claims, kind, queries.get(kind), ids)
                for offset in range(0, len(groups), _MAX_PARALLEL_TASKS):
                    async with asyncio.TaskGroup() as workers:
                        for group in groups[offset : offset + _MAX_PARALLEL_TASKS]:
                            workers.create_task(
                                self._advance_group(
                                    kind, group, now_ms, total, preceding_ms, sweep_started, hints
                                )
                            )
                            total += len(group)
                if postgres:
                    await claims.execute(text("SELECT pg_advisory_unlock_all()"))
                preceding_ms += (perf_counter() - started) * 1000
        return total

    async def _sweep_pages(self, queries, limit, discovery_guard):
        with PendingSnapshot() as pending:
            guard = discovery_guard() if discovery_guard else nullcontext(True)
            async with guard as acquired:
                if not acquired:
                    return
                async with self._pending_snapshot() as snapshot:
                    await self._capture(snapshot, pending, queries, limit=limit)
            pending.rewind()
            cursors = dict.fromkeys(pending.kinds())
            while cursors:
                for kind in tuple(cursors):
                    # Avoid claiming a whole component page while workers are busy.
                    size = limit if kind in queries else min(limit, _MAX_PARALLEL_TASKS)
                    ids = pending.read_batch(kind, size)
                    if ids:
                        yield kind, ids
                    else:
                        del cursors[kind]

    async def _claimed_groups(self, session, kind, query, ids):
        # The row locks end with the autocommit statement. Keep only nonblocking
        # session claims while each item commits or retries in its own transaction.
        if query is None:
            # Component-owned IDs are already scoped by their public pending ports.
            identity = func.unnest(cast(ids, ARRAY(String))).column_valued("id")
            page = select(identity, literal(None))
        else:
            model = query.column_descriptions[0]["entity"]
            identity = query.selected_columns[0]
            candidates = (
                query.add_columns(model.task_id)
                .where(identity.in_(ids))
                .order_by(identity)
                .with_for_update(skip_locked=True)
                .subquery()
            )
            identity = candidates.c[0]
            page = select(candidates).order_by(identity)
        owner = {
            "BIN_RELEASE_RESULT": "BIN",
            "INBOUND_REPORT": "INBOUND_PLATE",
            "OUTBOUND_REPORT": "OUTBOUND_PLATE",
            "SCAN2_RELEASE": "PASSAGE",
        }.get(kind, kind)
        claim = func.pg_try_advisory_lock(
            func.hashtext("smt_auto." + owner), func.hashtext(cast(identity, String))
        )
        groups = {}
        if not session.in_transaction():
            connection = await session.connection(
                execution_options={"isolation_level": "AUTOCOMMIT"}
            )
            # One disposable connection per active sweep. Return its pool slot
            # immediately; closing the session drops all claims on any exit.
            connection.sync_connection.detach()
        for record_id, task_id, acquired in await session.execute(page.add_columns(claim)):
            if acquired:
                # The same task shares one exclusive line lock. Commit each intent
                # before the next admission, without waiting for the arm Result.
                key = task_id if task_id is not None else record_id
                groups.setdefault(key, []).append(record_id)
        return list(groups.values())

    async def _advance_group(self, kind, ids, now_ms, total, preceding_ms, sweep_started, hints):
        for record_id in ids:
            started = perf_counter()
            try:
                if kind == "OUTBOUND_PLATE":
                    await self.advance(
                        kind,
                        record_id,
                        now_ms=now_ms,
                        timing={
                            "trigger": "sweep",
                            "plate_id": record_id,
                            "preceding_count": total,
                            "preceding_ms": preceding_ms,
                            "sweep_scan_ms": (started - sweep_started) * 1000 - preceding_ms,
                        },
                    )
                else:
                    await self.advance(kind, record_id, now_ms=now_ms)
            except WorkLineBusy:
                if hints is not None:
                    await hints.defer(kind, record_id, _busy_retry_delay_ms())
                else:
                    await self._defer_busy(kind, record_id, unix_ms(self.wms.clock()))
            except Exception as error:
                log_exception(
                    logger,
                    "SMT AUTO advance failed",
                    error,
                    component="smt_auto",
                    phase="advance",
                    context={"request_id": str(record_id)},
                )
            total += 1
            preceding_ms += (perf_counter() - started) * 1000

    async def _defer_busy(self, kind, record_id, now_ms, *, operation=None):
        model = {
            "INBOUND_DECISION": AutoInboundPlate,
            "OUTBOUND_DECISION": AutoOutboundPlate,
            "TASK": AutoTask,
            "BIN": AutoBinWork,
            "BIN_RELEASE_RESULT": AutoBinWork,
            "OUTBOUND_FACE": AutoOutboundSourceMember,
            **PLATE_MODELS,
        }.get(kind)
        factory = getattr(getattr(self, "capabilities", None), "session_factory", None)
        if model is None or factory is None:
            return
        identity = AutoTask.task_id if model is AutoTask else model.id
        if kind.endswith("_REPORT") and isinstance(record_id, str):
            identity = model.report_operation_id
        match = identity == record_id
        if kind.endswith("_DECISION"):
            decision = (
                AutoInboundDecisionRound
                if kind == "INBOUND_DECISION"
                else AutoOutboundDecisionRound
            )
            match = (
                select(decision.id)
                .where(
                    decision.operation == operation,
                    decision.operation_id == record_id,
                    decision.purpose.in_(("MATERIAL_DECIDE", "EMPTY_DECIDE")),
                    decision.unresolved,
                    decision.task_id == model.task_id,
                    decision.plate_id == model.id,
                )
                .exists()
            )
        try:
            async with factory() as session, session.begin():
                if not hasattr(session, "scalar"):
                    return
                if kind in ("TASK", "BIN_RELEASE_RESULT"):
                    # Eligibility can outlive the pending bit (e.g. cancellation recovery).
                    match &= identity.in_(self._pending(now_ms, include_future=True)[kind])
                row = await session.scalar(
                    select(model).where(match).with_for_update(skip_locked=True)
                )
                if row is None:
                    return
                if kind.endswith("_REPORT"):
                    if row.report_message_id is None or row.report_consumed_at_ms is not None:
                        return
                elif kind == "OUTBOUND_FACE":
                    if row.terminal_basis is not None:
                        return
                elif kind not in ("TASK", "BIN_RELEASE_RESULT") and not row.pending:
                    return
                next_check = now_ms + _busy_retry_delay_ms()
                if row.next_check_at_ms is None or row.next_check_at_ms < next_check:
                    row.next_check_at_ms = next_check
        except Exception as error:
            if isinstance(error, DBAPIError) and database_failure_code(error) == "55P03":
                return
            log_exception(
                logger,
                "SMT AUTO busy deferral failed",
                error,
                component="smt_auto",
                phase="defer",
                context={"request_id": str(record_id)},
            )

    async def _capture(self, snapshot, pending, queries, *, limit=1000):
        for kind, query in queries.items():
            column = query.selected_columns[0]
            await capture_query(snapshot, query, column, pending, kind)
        await capture_pages(
            pending,
            "RACK",
            lambda after_id, batch_size: self.dispatch.runnable_auto_ids(
                snapshot,
                after_id=after_id,
                limit=min(limit, batch_size),
            ),
        )
        for kind in ROLLER_KINDS:
            await capture_pages(
                pending,
                kind,
                lambda after_id, batch_size, kind=kind: self.roller.pending_snapshot_ids(
                    snapshot,
                    kind=kind,
                    after_id=after_id,
                    limit=min(limit, batch_size),
                ),
            )

    async def periodic_terminal(self) -> bool:
        now_ms = unix_ms(self.wms.clock())
        with PendingSnapshot() as pending:
            async with self._pending_snapshot() as session:
                await self._capture(session, pending, self._pending(now_ms, include_future=True))
                pending.rewind()
                session.info["smt_auto_periodic_check"] = True
                try:
                    return await external_wait(self, session, pending, now_ms)
                except NeedsExceptionHandling:
                    return False

    async def advance_original(
        self, session, kind, record_id, *, now_ms, operation=None, timing=None, nowait=False
    ):
        if kind == "CORRECT_RETURN_FACE_READY":
            first = await session.scalar(
                select(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.operation == "outbound.return_rack.work_plan@v1",
                    AutoOutboundDecisionRound.operation_id == record_id,
                )
            )
            if first is None:
                return None
            original_id = first.operation_id
            record_id = await session.scalar(
                select(AutoOutboundSourceMember.id).where(
                    AutoOutboundSourceMember.first_work_plan_round_id == first.id
                )
            )
            if record_id is None:
                return None
        decision = None
        decision_identity = None
        if kind == "OUTBOUND_DECISION":
            decision_identity = record_id
            purpose = (
                "EMPTY_DECIDE"
                if operation == OUTBOUND_EMPTY_DECISION_OPERATION
                else "MATERIAL_DECIDE"
            )
            decision = await session.scalar(
                select(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.operation == operation,
                    AutoOutboundDecisionRound.operation_id == record_id,
                    AutoOutboundDecisionRound.purpose == purpose,
                    AutoOutboundDecisionRound.unresolved,
                )
            )
            if decision is None or decision.plate_id is None:
                return "NOT_FOUND"
            if timing is not None:
                timing.update(plate_id=decision.plate_id, message_id=decision.message_id)
            response = await read_decision(self.wms, session, decision)
            if response is None or (
                purpose == "MATERIAL_DECIDE" and response.response_data.get("result") != "ACCEPT"
            ):
                return None  # Preserve the normal wakeup for other decision outcomes.
            kind, record_id = "OUTBOUND_PLATE", decision.plate_id
        if kind == "INBOUND_REPORT" and isinstance(record_id, str):
            plate_id = await session.scalar(
                select(AutoInboundPlate.id).where(AutoInboundPlate.report_operation_id == record_id)
            )
            if plate_id is None:
                return "NOT_FOUND"
            work_line_id = await session.scalar(
                select(AutoTask.work_line_id)
                .join(AutoInboundPlate, AutoInboundPlate.task_id == AutoTask.task_id)
                .where(AutoInboundPlate.id == plate_id)
            )
            if work_line_id is not None:
                await lock_workline(session, work_line_id, nowait=nowait)
            return await self.inbound.advance_report(session, plate_id=plate_id, now_ms=now_ms)
        if kind == "INBOUND_DECISION":
            decision = await session.scalar(
                select(AutoInboundDecisionRound).where(
                    AutoInboundDecisionRound.operation == operation,
                    AutoInboundDecisionRound.operation_id == record_id,
                    AutoInboundDecisionRound.purpose.in_(("MATERIAL_DECIDE", "EMPTY_DECIDE")),
                    AutoInboundDecisionRound.unresolved,
                )
            )
            if decision is None or decision.plate_id is None:
                return "NOT_FOUND"
            if timing is not None:
                timing.update(plate_id=decision.plate_id, message_id=decision.message_id)
            if await read_decision(self.wms, session, decision) is None:
                return None
            kind, record_id = "INBOUND_PLATE", decision.plate_id
        if kind in ("INBOUND_REPORT", "OUTBOUND_REPORT"):
            flow = self.inbound if kind == "INBOUND_REPORT" else self.outbound
            model = AutoInboundPlate if kind == "INBOUND_REPORT" else AutoOutboundPlate
            work_line_id = await session.scalar(
                select(model.work_line_id).where(model.id == record_id)
            )
            if work_line_id is not None:
                await lock_workline(session, work_line_id, nowait=nowait)
            return await flow.advance_report(session, plate_id=record_id, now_ms=now_ms)
        if kind == "BIN_RELEASE_RESULT":
            work = await session.get(AutoBinWork, record_id)
            if work is None:
                return "NOT_FOUND"
            next_check_at_ms = getattr(work, "next_check_at_ms", None)
            if next_check_at_ms is not None and next_check_at_ms > now_ms:
                return "WAITING"
            await lock_workline(session, work.work_line_id, nowait=nowait)
            if next_check_at_ms is not None:
                await session.refresh(work, with_for_update={"nowait": nowait})
                work.next_check_at_ms = None
            return await self.task_flow.consume_release(
                session, work_line_id=work.work_line_id, arrival_id=work.arrival_id, now_ms=now_ms
            )
        if kind in ("RACK", "RACK_CYCLE"):
            job = await self.dispatch.progress(session, job_id=record_id)
            allowed = RACK_SOURCES if kind == "RACK" else ROLLER_SOURCES
            if job is None or job.origin.source_kind not in allowed:
                return "NOT_FOUND"
            line_id = job.origin.work_line_id
            await lock_line(
                session,
                self.dispatch,
                line_id,
                include_job_ids=(record_id,),
                task_id=job.origin.task_id,
                roller=self.roller,
                nowait=nowait,
            )
            if kind == "RACK":
                allow_new = await self._configured(session, line_id)
                if job.origin.task_id:
                    task = await session.get(AutoTask, job.origin.task_id)
                    allow_new = allow_new or (task is not None and task.status == "CANCELLED")
                return await self.racks.advance(
                    session,
                    job_id=record_id,
                    now_ms=now_ms,
                    allow_new=allow_new,
                )
            return await self.roller.advance(session, RollerWorkRef(kind, record_id))
        if kind in ROLLER_RECORDS:
            original = await self.roller.original_record(session, ROLLER_RECORDS[kind], record_id)
            line_id = original["work_line_id"]
            if kind == "SCAN2_RELEASE":
                await lock_workline(session, line_id, nowait=nowait)
                state = await self.task_flow.consume_release(
                    session, work_line_id=line_id, arrival_id=record_id, now_ms=now_ms
                )
                await self.roller.original_record(
                    session, "bin_passage", record_id, for_update=True, nowait=nowait
                )
                await self.roller.advance(session, RollerWorkRef(kind, record_id))
                return state
            job_id = original.get("rack_job_id") if kind == "FACE" else None
            await lock_line(
                session,
                self.dispatch,
                line_id,
                roller=self.roller,
                task_id=original["scope_id"]
                if original.get("scope_kind") == "TASK" or original.get("purpose") == "SUPPLY"
                else None,
                include_job_ids=(job_id,) if job_id else (),
                nowait=nowait,
            )
            return await self.roller.advance(session, RollerWorkRef(kind, record_id))

        model = {
            "TASK": AutoTask,
            "BIN": AutoBinWork,
            "BIN_RELEASE_RESULT": AutoBinWork,
            "OUTBOUND_FACE": AutoOutboundSourceMember,
            "CORRECT_RETURN_FACE_READY": AutoOutboundSourceMember,
            **PLATE_MODELS,
        }.get(kind)
        if model is None:
            raise ValueError("unsupported AUTO work kind")
        subject = await session.get(model, record_id)
        if subject is None:
            return None if kind == "CORRECT_RETURN_FACE_READY" else "NOT_FOUND"
        task = await session.get(AutoTask, subject.task_id) if subject.task_id else None
        if task is None and kind != "BIN":
            return None if kind == "CORRECT_RETURN_FACE_READY" else "NOT_FOUND"
        check_owner = task if kind == "TASK" else subject
        next_check_at_ms = getattr(check_owner, "next_check_at_ms", None)
        if next_check_at_ms is not None and next_check_at_ms > now_ms:
            return "WAITING"
        line_id = subject.work_line_id if kind == "BIN" else task.work_line_id
        if timing is not None:
            timing["work_line_id"] = line_id
        bindings = await lock_line(
            session,
            self.dispatch,
            line_id,
            roller=self.roller,
            timing=timing,
            task_id=task.task_id if task is not None else None,
            material_id=record_id if kind in PLATE_MODELS else None,
            nowait=nowait,
        )
        await session.refresh(subject)
        if next_check_at_ms is not None:
            check_owner.next_check_at_ms = None
        if decision is not None:
            await session.refresh(decision)
            if (
                not decision.unresolved
                or (decision.purpose == "MATERIAL_DECIDE" and not subject.pending)
                or (decision_identity is not None and decision.operation_id != decision_identity)
            ):
                return "ALREADY_ADVANCED"
        if kind == "CORRECT_RETURN_FACE_READY":
            replacement = await self.work_plans.start_return_face(
                session,
                work_line_id=line_id,
                member_id=record_id,
                now_ms=now_ms,
                correct_operation_id=original_id,
            )
            return replacement.operation_id if replacement else None
        configured = await self._configured(session, line_id)
        if kind == "TASK":
            if task.status == "QUEUED":
                if configured:
                    return await self.prepare_next(
                        session, work_line_id=line_id, now_ms=now_ms, candidate_id=task.task_id
                    )
                return "WAITING"
            if task.status == "CANCELLED" or (
                task.status in ("PREPARING", "EXECUTING")
                and (not task.prepare_accepted or task.prepare_accepted_at_ms is None)
            ):
                await self.advance_prepare(session, task_id=record_id, now_ms=now_ms)
            if configured or task.status == "CANCELLED":
                inbound = SourceFlow(self.inbound)
                outbound = OutboundRacks(self.outbound)
                flow = inbound if task.business_type == "inbound" else outbound
                await flow.advance(session, task_id=record_id, now_ms=now_ms)
            return await self.task_flow.advance(
                session, task_id=record_id, now_ms=now_ms, allow_new=configured
            )
        if kind == "BIN":
            await self.work_plans.consume_bin(
                session,
                work_line_id=line_id,
                arrival_id=subject.arrival_id,
                now_ms=now_ms,
                task_id=task.task_id if task is not None else None,
                locked_bindings=bindings,
            )
            if configured:
                await self.work_plans.start_bin(
                    session,
                    work_line_id=line_id,
                    arrival_id=subject.arrival_id,
                    now_ms=now_ms,
                    task_id=task.task_id if task is not None else None,
                    locked_bindings=bindings,
                )
            if not configured and not (task is not None and task.status == "CANCELLED"):
                return "WAITING"
            return await self.task_flow.start_release(
                session, work_line_id=line_id, arrival_id=subject.arrival_id, now_ms=now_ms
            )
        if kind == "OUTBOUND_FACE":
            await self.work_plans.consume_return_face(
                session,
                work_line_id=line_id,
                member_id=record_id,
                now_ms=now_ms,
                locked_bindings=bindings,
            )
            if configured:
                return await self.work_plans.start_return_face(
                    session,
                    work_line_id=line_id,
                    member_id=record_id,
                    now_ms=now_ms,
                    locked_bindings=bindings,
                )
            return "WAITING"
        if kind == "INBOUND_PLATE":
            return await self.inbound.advance(
                session,
                work_line_id=line_id,
                plate_id=record_id,
                now_ms=now_ms,
                task_id=task.task_id,
                bindings=bindings,
            )
        if timing is not None:
            original_put = subject.put_command_code
            started = perf_counter()
            locks_before = timing["all_locks_ms"]
            result = await self.outbound.advance_locked(
                session,
                work_line_id=line_id,
                plate_id=record_id,
                now_ms=now_ms,
                bindings=bindings,
                timing=timing,
            )
            timing["processing_ms"] = max(
                0, (perf_counter() - started) * 1000 - (timing["all_locks_ms"] - locks_before)
            )
            if result is not None and result.put_command_code != original_put:
                timing["put_command_code"] = result.put_command_code
            return result
        return await self.outbound.advance_locked(
            session,
            work_line_id=line_id,
            plate_id=record_id,
            now_ms=now_ms,
            bindings=bindings,
        )
