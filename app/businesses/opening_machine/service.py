import logging
from math import ceil
from time import time_ns

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.businesses._shared.exception_notify import ExceptionNotify
from app.businesses._shared.periodic import awaiting_result
from app.core.identifiers import uuid7
from app.diagnostics import log_exception
from app.integrations.ecs_command import CommandOwner, TriggerResult
from app.models import WorkLine

from .admission import admission_error, lock_devices, read_capabilities
from .contract import LineContract
from .definition import POSITION_ROLES
from .ecs_command import (
    MAX_LOAD_PCS,
    MoveBackward,
    OpenCarton,
    OpeningLocation,
    PickAndPut,
    PickSource,
    TaskCompleted,
)
from .models import OpeningAction, OpeningCarton, OpeningSupplyEntry, OpeningTask

logger = logging.getLogger(__name__)


class OpeningMachineService:
    """Advance an opening task from durable WMS and ECS outcomes."""

    def __init__(
        self,
        capabilities,
        task_started,
        task_supply_report=None,
        carton_validate=None,
        carton_opened=None,
        *,
        contracts: dict[str, LineContract] | None = None,
    ):
        self.contracts = contracts or {}
        self.capabilities = capabilities
        self.task_started = task_started
        self.task_supply_report = task_supply_report
        self.carton_validate = carton_validate
        self.carton_opened = carton_opened

    def _ready(self, task, line):
        contract = self.contracts.get(task.workline_code)
        devices = line.device_bindings if line else {}
        if not contract:
            task.wait_reason = "ECS_CONTRACT_UNCONFIRMED"
            return False
        if (
            (
                task.state == "QUEUED"
                and not all(devices.get(k) for k in ("NG_BUFFER", "BEFORE_WORK"))
            )
            or not all(
                devices.get(role)
                for role in ("ARM01", "ARM02", "WORK", "CARTON_SCAN", "REMAINING_BUFFER")
            )
            or contract.completion_device
            not in (
                devices.get("REMAINING_BUFFER"),
                devices.get("COMPLETION"),
            )
        ):
            task.wait_reason = "ECS_BINDING_INCOMPLETE"
            return False
        if getattr(task, "wait_reason", None) in {
            "ECS_CONTRACT_UNCONFIRMED",
            "ECS_BINDING_INCOMPLETE",
            "ECS_AUTH_UNCONFIGURED",  # Older workers persisted this wait reason.
        }:
            task.wait_reason = None
        return True

    @staticmethod
    def _positions(line):
        bindings = line.position_bindings if line else {}
        positions = {key: bindings.get(key) for key, _ in POSITION_ROLES}
        if any(not value for value in positions.values()):
            return None
        return positions

    @staticmethod
    def _requested_qty(task, cover_type):
        value = getattr(task, f"{cover_type.lower()}_qty", None)
        return value if value is not None else task.requested_sets

    @staticmethod
    def _processed_qty(task, cover_type):
        return getattr(task, f"{cover_type.lower()}_processed_qty", 0) or 0

    @classmethod
    def _remaining_qty(cls, task, cover_type):
        return max(cls._requested_qty(task, cover_type) - cls._processed_qty(task, cover_type), 0)

    @staticmethod
    def _supply_counts(qty):
        return {"drawn_pcs": qty, "success_pcs": qty, "ng_pcs": 0}

    async def submit_supply_report(
        self,
        session: AsyncSession,
        *,
        task_id: str,
        product_code: str,
        execution_target_sets: int,
        upper: dict,
        lower: dict,
        operation_id: str,
    ):
        """Persist the final two-sided supply facts and enqueue the WMS report atomically."""
        if self.task_supply_report is None:
            raise RuntimeError(
                "OpeningMachineService requires the registered supply-report payload"
            )
        payload = self.task_supply_report(
            task_id=task_id,
            product_code=product_code,
            execution_target_sets=execution_target_sets,
            upper=upper,
            lower=lower,
        )
        task = await session.scalar(
            select(OpeningTask).where(OpeningTask.task_id == task_id).with_for_update()
        )
        if task is None or task.state != "STARTED" or task.product_code != product_code:
            raise ValueError("opening task is not eligible for a supply report")
        if task.execution_target_sets != execution_target_sets:
            raise ValueError("execution target does not match the started task")
        for cover_type, totals in (("UPPER", upper), ("LOWER", lower)):
            if totals["drawn_pcs"] != self._processed_qty(task, cover_type):
                raise ValueError(
                    f"{cover_type.lower()} supply total does not match processed quantity"
                )

        existing = await session.scalar(
            select(OpeningSupplyEntry)
            .where(OpeningSupplyEntry.operation_id == operation_id)
            .with_for_update()
        )
        report_data = payload.model_dump()
        if existing is not None and existing.payload != report_data:
            raise ValueError("supply report operation id is already bound to different data")

        reference = await self.capabilities.wms.send(session, payload, operation_id=operation_id)
        if existing is not None:
            task.supply_report_operation_id = operation_id
            task.supply_report_message_id = reference.message_id
            return reference

        session.add_all(
            [
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id=task.upper_carton_id,
                    product_code=product_code,
                    cover_type="UPPER",
                    sequence_no=1,
                    drawn_pcs=upper["drawn_pcs"],
                    success_pcs=upper["success_pcs"],
                    ng_pcs=upper["ng_pcs"],
                    operation_id=operation_id,
                    pending=True,
                    payload=report_data,
                ),
                OpeningSupplyEntry(
                    id=str(uuid7()),
                    task_id=task_id,
                    carton_id=task.lower_carton_id,
                    product_code=product_code,
                    cover_type="LOWER",
                    sequence_no=1,
                    drawn_pcs=lower["drawn_pcs"],
                    success_pcs=lower["success_pcs"],
                    ng_pcs=lower["ng_pcs"],
                    pending=True,
                    payload=report_data,
                ),
            ]
        )
        task.supply_report_operation_id = operation_id
        task.supply_report_message_id = reference.message_id
        task.pending = True
        return reference

    @staticmethod
    def _eligible_task():
        # A task awaiting WMS completion still owns its line even when pending is false.
        other = aliased(OpeningTask)
        ahead = (other.dispatch_sequence < OpeningTask.dispatch_sequence) | (
            (other.dispatch_sequence == OpeningTask.dispatch_sequence) & (other.id < OpeningTask.id)
        )
        blocked = (
            select(other.id)
            .where(
                other.workline_code == OpeningTask.workline_code,
                other.state.in_(("STARTING", "STARTED"))
                | ((other.state == "COMPLETED") & other.pending.is_(True))
                | ((other.state == "QUEUED") & ahead),
            )
            .exists()
        )
        # Older workers cleared pending on the last load, before creating the report.
        unreported = (
            (OpeningTask.state == "STARTED")
            & (
                OpeningTask.wait_reason.is_(None)
                | OpeningTask.wait_reason.in_(
                    (
                        "ECS_CONTRACT_UNCONFIRMED",
                        "ECS_BINDING_INCOMPLETE",
                    )
                )
            )
            & OpeningTask.supply_report_operation_id.is_(None)
            & OpeningTask.supply_report_message_id.is_(None)
            & (
                OpeningTask.upper_processed_qty
                == func.coalesce(OpeningTask.upper_qty, OpeningTask.requested_sets)
            )
            & (
                OpeningTask.lower_processed_qty
                == func.coalesce(OpeningTask.lower_qty, OpeningTask.requested_sets)
            )
        )
        return unreported | (
            OpeningTask.pending.is_(True) & ((OpeningTask.state != "QUEUED") | ~blocked)
        )

    @staticmethod
    def _load_error(action, command):
        """A legacy OPEN_CARTON success cannot prove material transfer."""
        if (
            command.task_type != "CARTON_LOAD_REQUEST"
            or action.request_data.get("ecs_command_type", "CartonLoadRequest")
            != "CartonLoadRequest"
        ):
            return "LOAD_TRANSFER_UNCONFIRMED"
        details = command.result.get("data") or {}
        if "actual_qty" in details and (
            type(details["actual_qty"]) is not int
            or details["actual_qty"] != action.request_data.get("planned_qty")
        ):
            return "LOAD_QUANTITY_DISCREPANCY"
        return None

    async def _confirmed_supply(self, session, task):
        """Lock the original results through report creation, including previously settled loads."""
        if not task.execution_target_sets or await session.scalar(
            select(OpeningSupplyEntry.id).where(OpeningSupplyEntry.task_id == task.task_id)
        ):
            return False
        actions = await session.scalars(
            select(OpeningAction)
            .where(OpeningAction.task_id == task.task_id)
            .order_by(OpeningAction.id)
            .with_for_update()
        )
        totals = {"UPPER": 0, "LOWER": 0}
        returned = set()
        for action in actions:
            if action.state != "APPLIED" or action.pending or not action.command_code:
                return False
            command = await self.capabilities.ecs.get_command(
                session,
                owner=CommandOwner("opening_machine"),
                command_code=action.command_code,
                for_update=True,
            )
            if (
                not command
                or command.needs_reconciliation
                or (command.result or {}).get("result") != "SUCCESS"
            ):
                return False
            if action.kind == "CARTON_LOAD_REQUEST":
                if self._load_error(action, command):
                    return False
                cover = action.request_data.get("cover_type")
                qty = action.request_data.get("planned_qty")
                if cover not in totals or type(qty) is not int or not 0 < qty <= MAX_LOAD_PCS:
                    return False
                totals[cover] += qty
            elif action.kind == "OPEN_CARTON":
                if not action.request_data.get("settled"):
                    return False
                cover = action.request_data.get("cover_type")
                qty = action.request_data.get("planned_qty")
                settled_qty = action.request_data.get("settled_qty")
                work_arrived = action.request_data.get("work_arrived") is True
                cache_arrived = action.request_data.get("cache_arrived") is True
                if (
                    cover not in totals
                    or type(qty) is not int
                    or not 0 < qty <= MAX_LOAD_PCS
                    or type(settled_qty) is not int
                    or settled_qty != qty
                    or work_arrived == cache_arrived
                ):
                    return False
                carton_id = getattr(action, "carton_id", None)
                if not carton_id:
                    return False
                carton = await session.scalar(
                    select(OpeningCarton)
                    .where(
                        OpeningCarton.task_id == action.task_id,
                        OpeningCarton.carton_id == carton_id,
                    )
                    .with_for_update()
                )
                if carton is None or carton.cover_type != cover:
                    return False
                if work_arrived and (
                    carton.location != "OP-WORK01" or carton.state not in ("AT_WORK", "CONSUMED")
                ):
                    return False
                if cache_arrived and (carton.location != "OP-BUFFER01" or carton.state != "CACHED"):
                    return False
                totals[cover] += qty
            elif action.kind == "MOVE_BACKWARD" and not action.request_data.get("work_arrived"):
                return False
            elif action.kind == "MOVE_BACKWARD":
                carton_id = getattr(action, "carton_id", None)
                if not carton_id:
                    return False
                carton = await session.scalar(
                    select(OpeningCarton)
                    .where(OpeningCarton.carton_id == carton_id)
                    .with_for_update()
                )
                if (
                    carton is None
                    or carton.location != "OP-WORK01"
                    or carton.state not in ("AT_WORK", "CONSUMED")
                    or carton.source_command_code != action.request_data.get("source_command_code")
                ):
                    return False
                returned.add(carton_id)
        if any(qty != self._processed_qty(task, cover) for cover, qty in totals.items()):
            # Reused stock has no new opening command. Recheck the original Result
            # under lock before including its deduction in this order's report.
            key = task.started_operation_id
            if not key:
                return False
            reused = await session.scalars(
                select(OpeningAction)
                .where(
                    OpeningAction.kind == "OPEN_CARTON",
                    OpeningAction.request_data["reuse"][key].as_integer().is_not(None),
                )
                .with_for_update()
            )
            for opening in reused:
                carton = await session.scalar(
                    select(OpeningCarton)
                    .where(OpeningCarton.carton_id == opening.carton_id)
                    .with_for_update()
                )
                qty = opening.request_data["reuse"][key]
                if (
                    carton is None
                    or carton.location != "OP-WORK01"
                    or carton.state not in ("AT_WORK", "CONSUMED")
                    or type(qty) is not int
                    or not 0 < qty <= MAX_LOAD_PCS
                    or not self._matches_stock(opening, carton)
                    or not await self._confirmed_tail(session, task, carton)
                ):
                    return False
                totals[carton.cover_type] += qty
                returned.discard(carton.carton_id)
        if returned:
            return False
        return all(qty == self._processed_qty(task, cover) for cover, qty in totals.items())

    @staticmethod
    def _matches_stock(opening, carton):
        data = opening.request_data
        return (
            carton.source_command_code
            and data.get("source_command_code") == carton.source_command_code
            and data.get("settled_qty") == data["planned_qty"]
            and data.get("outbound", {}).get("outbound_qty")
            == carton.available_pcs + data["planned_qty"] + sum(data.get("reuse", {}).values())
        )

    async def _confirmed_tail_cache(self, session, task, action, carton):
        """Match the old box projection to the original, locked successful load."""
        cover = carton.cover_type
        other = "LOWER" if cover == "UPPER" else "UPPER"
        qty = action.request_data.get("planned_qty")
        settled_in_buffer = carton.location == "OP-BUFFER01" and not action.pending
        if (
            action.request_data.get("task_id") != task.task_id
            or action.request_data.get("carton_id") != carton.carton_id
            or action.request_data.get("product_code") != task.product_code
            or action.request_data.get("cover_type") != cover
            or type(qty) is not int
            or carton.product_code != task.product_code
            or (not settled_in_buffer and not self._remaining_qty(task, other))
            or not 0 < qty <= MAX_LOAD_PCS
            or await session.scalar(
                select(OpeningAction.id).where(
                    OpeningAction.carton_id == carton.carton_id,
                    OpeningAction.id != action.id,
                    # UUIDv7 has a random suffix. A tie in the timestamp prefix
                    # cannot prove that this was the last movement of the box.
                    func.substr(OpeningAction.id, 1, 13) >= action.id[:13],
                    OpeningAction.kind.in_(("MOVE_BACKWARD", "CARTON_LOAD_REQUEST", "OPEN_CARTON")),
                )
            )
        ):
            return False
        if settled_in_buffer:
            return qty <= self._processed_qty(task, cover) == self._requested_qty(task, cover)
        if action.request_data.get("settled_cache_arrival"):
            return (
                carton.state == "AT_WORK"
                and carton.location == "OP-WORK01"
                and carton.available_pcs > 0
                and qty <= self._processed_qty(task, cover) == self._requested_qty(task, cover)
                and (carton.source_command_code or task.task_id)
                == action.request_data.get("source_command_code")
            )
        # The legacy event moved the box before the worker consumed the load.
        return (
            carton.location == "OP-BUFFER01"
            and carton.source_command_code == action.command_code
            and qty == self._remaining_qty(task, cover) < carton.available_pcs
        )

    async def _confirmed_tail(self, session, task, carton, *, cached=False):
        # A newer successful load cannot clear a conflict in an earlier deduction.
        loads = (
            await session.scalars(
                select(OpeningAction)
                .where(
                    OpeningAction.carton_id == carton.carton_id,
                    OpeningAction.kind.in_(("CARTON_LOAD_REQUEST", "OPEN_CARTON")),
                )
                .order_by(OpeningAction.id.desc())
                .with_for_update()
            )
        ).all()
        if not loads:
            return not cached  # Only initial work-position stock can lack a load.
        latest = loads[0]
        if len(loads) > 1 and loads[1].id[:13] == latest.id[:13]:
            return False  # UUIDv7 suffixes cannot order same-millisecond loads.
        deducted = {}
        for load in loads:
            data = load.request_data
            qty = data.get("planned_qty")
            if (
                not load.command_code
                or load.state != "APPLIED"
                or load.pending
                or data.get("task_id") != load.task_id
                or data.get("carton_id") != carton.carton_id
                or data.get("cover_type") != carton.cover_type
                or data.get("product_code") != carton.product_code
                or type(qty) is not int
                or not 0 < qty <= MAX_LOAD_PCS
            ):
                return False
            if load.kind == "OPEN_CARTON" and not data.get("settled"):
                return False
            owner = await session.scalar(
                select(OpeningTask)
                .where(
                    OpeningTask.task_id == load.task_id,
                    OpeningTask.state.in_(("STARTED", "COMPLETED")),
                    OpeningTask.workline_code == task.workline_code,
                    OpeningTask.product_code == carton.product_code,
                )
                .with_for_update()
            )
            deducted[load.task_id] = deducted.get(load.task_id, 0) + qty
            if not owner or self._processed_qty(owner, carton.cover_type) < deducted[load.task_id]:
                return False
            command = await self.capabilities.ecs.get_command(
                session,
                owner=CommandOwner("opening_machine"),
                command_code=load.command_code,
                for_update=True,
            )
            if (
                not command
                or command.needs_reconciliation
                or (command.result or {}).get("result") != "SUCCESS"
                or (load.kind == "CARTON_LOAD_REQUEST" and self._load_error(load, command))
            ):
                return False
            if (
                cached
                and load is latest
                and (
                    carton.source_command_code != latest.request_data.get("source_command_code")
                    or not await self._confirmed_tail_cache(session, owner, latest, carton)
                )
            ):
                return False
        if cached:
            # Old workers could overwrite CACHED after the arrival event.
            carton.state = "CACHED"
            return True
        if carton.source_command_code not in (
            None,
            latest.command_code,
            latest.request_data.get("source_command_code"),
        ):
            # The current order can already have returned this box from BUFFER01.
            if not await session.scalar(
                select(OpeningAction.id).where(
                    OpeningAction.task_id == task.task_id,
                    OpeningAction.carton_id == carton.carton_id,
                    OpeningAction.command_code == carton.source_command_code,
                    OpeningAction.kind == "MOVE_BACKWARD",
                    OpeningAction.state == "APPLIED",
                    OpeningAction.pending.is_(False),
                )
            ):
                return False
        return True

    async def _station(self, session, task, opened=None):
        boxes = (
            select(OpeningCarton)
            .join(OpeningTask, OpeningTask.task_id == OpeningCarton.task_id)
            .where(
                OpeningTask.workline_code == task.workline_code,
                OpeningCarton.available_pcs > 0,
            )
            .with_for_update(of=OpeningCarton)
        )
        work = opened or await session.scalar(
            boxes.where(OpeningCarton.location == "OP-WORK01", OpeningCarton.state == "AT_WORK")
        )
        cached = await session.scalar(
            boxes.where(
                OpeningCarton.location == "OP-BUFFER01",
                OpeningCarton.state.in_(("CACHED", "AT_WORK")),
            )
        )
        if any(box and box.product_code != task.product_code for box in (work, cached)):
            return work, cached, "CARTON_PRODUCT_MISMATCH"
        if any(
            box
            and min(box.available_pcs, self._remaining_qty(task, box.cover_type))
            > min(MAX_LOAD_PCS, self.contracts[task.workline_code].pcs_per_board * 1000)
            for box in (work, cached)
        ):
            return work, cached, "LOAD_QUANTITY_EXCEEDED"
        if (
            work
            and work.task_id != task.task_id
            and not await self._confirmed_tail(session, task, work)
        ):
            return work, cached, "LEGACY_SUPPLY_UNCONFIRMED"
        # Older receivers could mark a box CACHED without checking its source.
        if cached and not await self._confirmed_tail(session, task, cached, cached=True):
            return work, cached, "LEGACY_CACHE_UNCONFIRMED"
        # Only a non-final tail needs somewhere to park.
        if work and cached and self._remaining_qty(task, work.cover_type) < work.available_pcs:
            other = "LOWER" if work.cover_type == "UPPER" else "UPPER"
            if self._remaining_qty(task, other):
                return work, cached, "BOTH_POSITIONS_OCCUPIED"
        return work, cached, None

    async def scan_pending(self, *, limit: int = 100) -> int:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        total = 0
        after = ceiling = None
        while True:
            count, after, ceiling = await self._scan_page(limit, after, ceiling)
            total += count
            if after is None:
                return total

    @staticmethod
    def _active_actions(task_id, *, include_arrivals=False):
        # Older workers cleared pending before arrival or load registration.
        # Never resume them after the carton has advanced to the next action.
        unresolved = (
            OpeningAction.kind.in_(("PICK_AND_PUT", "MOVE_BACKWARD", "OPEN_CARTON"))
            & OpeningAction.request_data["removed"].as_boolean().is_not(True)
            & (
                (
                    (OpeningAction.kind != "MOVE_BACKWARD")
                    & OpeningAction.request_data["settled"].as_boolean().is_not(True)
                )
                | (
                    ((OpeningAction.kind == "MOVE_BACKWARD") | include_arrivals)
                    & OpeningAction.request_data["work_arrived"].as_boolean().is_not(True)
                    & OpeningAction.request_data["cache_arrived"].as_boolean().is_not(True)
                )
            )
            & ~OpeningAction.has_carton_successor()
        )
        return select(OpeningAction).where(
            OpeningAction.task_id == task_id,
            OpeningAction.kind.in_(
                (
                    "PICK_AND_PUT",
                    "OPEN_CARTON",
                    "CARTON_LOAD_REQUEST",
                    "MOVE_BACKWARD",
                )
            ),
            OpeningAction.state.in_(("SENT", "FAILED"))
            | ((OpeningAction.state == "APPLIED") & (OpeningAction.pending.is_(True) | unresolved)),
        )

    async def _external_wait(self, session, task):
        if task.state != "STARTED":
            return False
        if task.supply_report_operation_id or task.supply_report_message_id:
            if task.pending or not (
                task.supply_report_operation_id and task.supply_report_message_id
            ):
                return False
            # The scan cleared pending after consuming the report. Only WMS can close the order.
            result = await self.capabilities.wms.get_result(
                session,
                message_id=task.supply_report_message_id,
                operation="opening_machine.task.supply_report@v1",
                operation_id=task.supply_report_operation_id,
            )
            return (
                result.availability == "FOUND"
                and result.message_id == task.supply_report_message_id
                and result.operation_id == task.supply_report_operation_id
                and result.operation == "opening_machine.task.supply_report@v1"
                and result.delivery_status == "DONE"
                and result.response_code in {"RECORDED", "DUPLICATE"}
            )
        if not task.pending or self.capabilities.ecs is None:
            return False
        complete = not any(self._remaining_qty(task, cover) for cover in ("UPPER", "LOWER"))
        actions = (
            await session.scalars(self._active_actions(task.task_id, include_arrivals=complete))
        ).all()
        if not actions:
            return False
        for action in actions:
            if not action.command_code:
                return False
            command = await self.capabilities.ecs.get_command(
                session, owner=CommandOwner("opening_machine"), command_code=action.command_code
            )
            if (
                not command
                or command.command_code != action.command_code
                or command.device_code != action.device_code
                or command.task_type != action.kind
            ):
                return False
            if action.state == "SENT":
                return len(actions) == 1 and awaiting_result(command, action.command_code)
            data = action.request_data
            if (
                action.kind != "OPEN_CARTON"
                or action.state != "APPLIED"
                or command.status != "SUCCEEDED"
                or command.hold_reason
                or command.needs_reconciliation
                or not command.applied_result_id
                or not isinstance(data.get("outbound"), dict)
                or data["outbound"].get("result_id") != command.applied_result_id
                or (command.result or {}).get("result") != "SUCCESS"
                or data.get("settled") is not True
                or type(data.get("planned_qty")) is not int
                or not 0 < data["planned_qty"] <= MAX_LOAD_PCS
                or type(data.get("settled_qty")) is not int
                or data.get("work_arrived")
                or data.get("cache_arrived")
                or not data.get("source_command_code")
            ):
                return False
            carton = await session.scalar(
                select(OpeningCarton).where(
                    OpeningCarton.task_id == task.task_id,
                    OpeningCarton.carton_id == action.carton_id,
                    OpeningCarton.cover_type == data.get("cover_type"),
                    OpeningCarton.state == "RESERVED",
                )
            )
            if not carton or not self._matches_stock(action, carton):
                return False
        return True

    async def periodic_terminal(self) -> bool:
        async with self.capabilities.session_factory() as session, session.begin():
            if session.get_bind().dialect.name == "postgresql":
                await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
                await session.execute(text("SET TRANSACTION READ ONLY"))
            # A queued order behind a line owner cannot run until that owner changes.
            tasks = await session.scalars(
                select(OpeningTask).where(
                    self._eligible_task() | OpeningTask.state.in_(("STARTING", "STARTED"))
                )
            )
            for task in tasks:
                if not await self._external_wait(session, task):
                    return False
            return True

    async def _scan_page(self, limit, after, ceiling):
        async with self.capabilities.session_factory() as session, session.begin():
            query = select(OpeningTask.id, OpeningTask.workline_code, OpeningTask.state).where(
                self._eligible_task()
            )
            if after is not None:
                query = query.where(OpeningTask.id > after, OpeningTask.id <= ceiling)
            candidates = (await session.execute(query.order_by(OpeningTask.id).limit(limit))).all()
            if not candidates:
                return 0, None, ceiling
            # Advance over the selected IDs even if the lock-time recheck drops rows.
            cursor = candidates[-1].id if len(candidates) == limit else None
            if cursor is not None and ceiling is None:
                ceiling = await session.scalar(select(func.max(OpeningTask.id)))

        queued_lines = {
            row.workline_code
            for row in candidates
            if row.state == "QUEUED" and row.workline_code in self.contracts
        }
        devices = await read_capabilities(self.capabilities.session_factory, queued_lines)

        async with self.capabilities.session_factory() as session, session.begin():
            # ARM02 callbacks and ECS authorization both lock the workline.
            lines = await session.scalars(
                select(WorkLine)
                .where(
                    WorkLine.line_code.in_({row.workline_code for row in candidates}),
                    WorkLine.business_code == "opening_machine",
                    WorkLine.is_enabled.is_(True),
                )
                .order_by(WorkLine.id)
                .with_for_update()
            )
            lines_by_code = {line.line_code: line for line in lines}
            bound = await lock_devices(
                session,
                [line.id for code, line in lines_by_code.items() if code in queued_lines],
                devices,
            )
            # Older workers started multiple orders on one line. Count owners
            # outside the scan page, including orders waiting for WMS or ECS close.
            contested = set(
                (
                    await session.scalars(
                        select(OpeningTask.workline_code)
                        .where(
                            OpeningTask.workline_code.in_(lines_by_code),
                            OpeningTask.state.in_(("STARTING", "STARTED"))
                            | ((OpeningTask.state == "COMPLETED") & OpeningTask.pending.is_(True)),
                        )
                        .group_by(OpeningTask.workline_code)
                        .having(func.count() > 1)
                    )
                ).all()
            )
            tasks = (
                await session.scalars(
                    select(OpeningTask)
                    .where(
                        OpeningTask.id.in_([row.id for row in candidates]),
                        self._eligible_task(),
                    )
                    .order_by(OpeningTask.id)
                    .with_for_update()
                )
            ).all()
            for task in tasks:
                if task.state == "QUEUED":
                    continue
                if getattr(task, "wait_reason", None) == "REMOVAL_OUTBOUND_CONFLICT":
                    continue
                supply_operation_id = getattr(task, "supply_report_operation_id", None)
                supply_message_id = getattr(task, "supply_report_message_id", None)
                if supply_operation_id and supply_message_id:
                    report_result = await self.capabilities.wms.get_result(
                        session,
                        message_id=supply_message_id,
                        operation="opening_machine.task.supply_report@v1",
                        operation_id=supply_operation_id,
                    )
                    recorded = (
                        report_result.delivery_status == "DONE"
                        and report_result.response_code in {"RECORDED", "DUPLICATE"}
                    )
                    # A matching WMS completion can precede the HTTP receipt.
                    confirmed_by_notice = (
                        task.state == "COMPLETED"
                        and report_result.delivery_status != "FAILED"
                        and (report_result.dispatch_in_progress or report_result.delivery_uncertain)
                    )
                    if not (recorded or confirmed_by_notice):
                        if task.state == "COMPLETED":
                            task.wait_reason = "SUPPLY_REPORT_UNCONFIRMED"
                        task.pending = True
                        continue
                    entries = (
                        await session.scalars(
                            select(OpeningSupplyEntry)
                            .where(OpeningSupplyEntry.task_id == task.task_id)
                            .with_for_update()
                        )
                    ).all()
                    if not entries:
                        task.pending = True
                        continue
                    if task.wait_reason == "SUPPLY_REPORT_UNCONFIRMED":
                        task.wait_reason = None
                    for entry in entries:
                        entry.pending = False
                    if task.state != "COMPLETED":
                        task.pending = False
                        continue
                if task.state == "COMPLETED":
                    await self._advance_completed_task(
                        session, task, lines_by_code.get(task.workline_code)
                    )
                    continue
                line = lines_by_code.get(task.workline_code)
                # Admission gates new work, not the consumption of frozen receipts.
                ready = self._ready(task, line)
                contract = self.contracts.get(task.workline_code)
                # Consume existing receipts even when no new physical work is safe.
                blocked = task.workline_code in contested
                if blocked and not getattr(task, "wait_reason", None):
                    task.wait_reason = "MULTIPLE_ACTIVE_TASKS"
                elif not blocked and getattr(task, "wait_reason", None) == "MULTIPLE_ACTIVE_TASKS":
                    task.wait_reason = None
                action = None
                opened = None
                ecs = getattr(self.capabilities, "ecs", None)
                if ecs is not None and hasattr(ecs, "get_command"):
                    active = await session.scalars(
                        self._active_actions(task.task_id).limit(2).with_for_update()
                    )
                    actions = active.all()
                    if len(actions) > 1:
                        task.wait_reason = "AMBIGUOUS_OPENING_ACTION"
                        continue
                    action = actions[0] if actions else None
                    if not task.pending and action is not None:
                        task.wait_reason = "LEGACY_SUPPLY_UNCONFIRMED"
                        continue
                if action is not None:
                    if action.state == "FAILED":
                        task.wait_reason = f"{action.kind}_FAILED"
                        continue
                    action_kind = action.kind
                    if action_kind == "CARTON_LOAD_REQUEST" and action.state == "APPLIED":
                        if not getattr(action, "pending", True):
                            action = None
                    if action is None:
                        action_kind = None
                if action is not None:
                    command = await ecs.get_command(
                        session,
                        owner=CommandOwner("opening_machine"),
                        command_code=action.command_code,
                        for_update=True,
                    )
                    if getattr(command, "needs_reconciliation", False):
                        task.wait_reason = "ACTION_RESULT_CONFLICT"
                        task.pending = True
                        continue
                    if command is None or command.result is None:
                        task.pending = True
                        continue
                    result_status = command.result.get("result")
                    if result_status not in {"SUCCESS", "FAILED"}:
                        task.pending = True
                        continue
                    action.state = "APPLIED" if result_status == "SUCCESS" else "FAILED"
                    if action.state == "FAILED":
                        task.wait_reason = f"{action_kind}_FAILED"
                        task.pending = True
                        if not ready or not contract.exception_notify:
                            continue
                        try:
                            async with session.begin_nested():
                                await self._notify_failed_action(session, task, action, command)
                        except Exception as error:
                            log_exception(
                                logger,
                                "Opening machine exception notification was not persisted",
                                error,
                                component="opening_machine",
                                phase="exception_notify",
                                context={"task_id": task.task_id},
                            )
                        task.pending = True
                        continue
                    if action_kind == "PICK_AND_PUT":
                        details = command.result.get("data") or {}
                        if (
                            "actual_qty" in details
                            and (
                                type(details["actual_qty"]) is not int or details["actual_qty"] != 1
                            )
                        ) or details.get("pick_and_put_result", "PUT_FINISHED") != "PUT_FINISHED":
                            task.wait_reason = "PICK_RESULT_UNCONFIRMED"
                            action.pending = True
                            continue
                        action.pending = True
                        validation = action.request_data.get("validation")
                        if "removal_receipt" in action.request_data and not validation:
                            task.wait_reason = "REMOVAL_UNCONFIRMED"
                            continue
                        if (
                            not blocked
                            and (ready or validation)
                            and (action.carton_id is not None or action.request_data.get("barcode"))
                        ):
                            await self._advance_pick(
                                session,
                                task,
                                lines_by_code.get(task.workline_code),
                                action,
                                command,
                            )
                        continue
                    if action_kind == "OPEN_CARTON":
                        opened = await session.scalar(
                            select(OpeningCarton)
                            .where(
                                OpeningCarton.carton_id == action.carton_id,
                                OpeningCarton.task_id == task.task_id,
                                OpeningCarton.source_command_code
                                == action.request_data["source_command_code"],
                                OpeningCarton.state.in_(("RESERVED", "AT_WORK", "CACHED")),
                            )
                            .with_for_update()
                        )
                        if (
                            opened is None
                            or command.task_type != "OPEN_CARTON"
                            or not command.applied_result_id
                        ):
                            task.wait_reason = "ACTION_RESULT_CONFLICT"
                            continue
                        await self._record_outbound(session, action, opened, command)
                        if not action.request_data.get("settled"):
                            planned_qty = action.request_data.get("planned_qty")
                            limit_qty = min(
                                opened.available_pcs,
                                self._remaining_qty(task, opened.cover_type),
                            )
                            if type(planned_qty) is not int or not 0 < planned_qty <= limit_qty:
                                task.wait_reason = "LOAD_QUANTITY_EXCEEDED"
                                task.pending = True
                                continue
                            opened.available_pcs -= planned_qty
                            processed_attr = f"{opened.cover_type.lower()}_processed_qty"
                            setattr(
                                task,
                                processed_attr,
                                getattr(task, processed_attr, 0) + planned_qty,
                            )
                            action.request_data = {
                                **action.request_data,
                                "settled": True,
                                "settled_qty": planned_qty,
                            }
                        if action.request_data.get("work_arrived"):
                            opened.state = "CONSUMED" if opened.available_pcs == 0 else "AT_WORK"
                            opened.location = "OP-WORK01"
                        elif action.request_data.get("cache_arrived"):
                            opened.state = "CACHED"
                            opened.location = "OP-BUFFER01"
                        else:
                            opened.state = "RESERVED"
                            # A partially used carton still occupies the station until arrival.
                            if opened.available_pcs:
                                continue
                        action.pending = False
                        task.pending = True
                        continue
                    elif action_kind == "MOVE_BACKWARD":
                        action.pending = True
                        # MOVE_BACKWARD Result only confirms the command. The carton
                        # remains pending until the matching CARTON_ARRIVED event
                        # changes its business location to OP-WORK01.
                        moved_carton = await session.scalar(
                            select(OpeningCarton)
                            .where(OpeningCarton.carton_id == action.carton_id)
                            .with_for_update()
                        )
                        if (
                            moved_carton is not None
                            and moved_carton.state == "CACHED"
                            and action.request_data.get("work_arrived")
                        ):
                            moved_carton.location = "OP-WORK01"
                            moved_carton.state = "AT_WORK"
                        if (
                            moved_carton is None
                            or moved_carton.location != "OP-WORK01"
                            or moved_carton.state != "AT_WORK"
                            or not action.request_data.get("work_arrived")
                        ):
                            task.pending = True
                            continue
                        task.pending = True
                        action.pending = False
                        setattr(
                            task,
                            f"{moved_carton.cover_type.lower()}_carton_id",
                            moved_carton.carton_id,
                        )
                        continue
                    elif action_kind == "CARTON_LOAD_REQUEST":
                        # Keep a successful but unreconciled load active until it can be settled.
                        action.pending = True
                        carton = await session.scalar(
                            select(OpeningCarton)
                            .where(OpeningCarton.carton_id == action.carton_id)
                            .with_for_update()
                        )
                        planned_qty = (action.request_data or {}).get("planned_qty")
                        error_reason = self._load_error(action, command)
                        if error_reason:
                            task.wait_reason = error_reason
                            task.pending = True
                            continue
                        if carton is None or type(planned_qty) is not int:
                            task.pending = True
                            continue
                        cover = action.request_data["cover_type"]
                        limit_qty = min(carton.available_pcs, self._remaining_qty(task, cover))
                        cached = carton.state == "CACHED"
                        settled = action.request_data.get("settled_cache_arrival")
                        if cached or settled:
                            if not await self._confirmed_tail_cache(session, task, action, carton):
                                task.wait_reason = "LEGACY_CACHE_UNCONFIRMED"
                                continue
                            if task.wait_reason == "LEGACY_CACHE_UNCONFIRMED":
                                task.wait_reason = None
                            if settled:
                                # The old worker already deducted this load.
                                carton.source_command_code = action.command_code
                                carton.state = "CACHED"
                                carton.location = "OP-BUFFER01"
                                action.pending = False
                                continue
                        if (
                            carton.state not in ("AT_WORK", "CACHED")
                            or carton.cover_type != cover
                            or not 0 < planned_qty <= limit_qty
                        ):
                            task.pending = True
                            continue
                        carton.available_pcs -= planned_qty
                        carton.state = "CONSUMED" if carton.available_pcs == 0 else "AT_WORK"
                        processed_attr = f"{cover.lower()}_processed_qty"
                        setattr(
                            task, processed_attr, getattr(task, processed_attr, 0) + planned_qty
                        )
                        action.pending = False
                        carton.source_command_code = action.command_code
                        if cached or (
                            carton.available_pcs and action.request_data.get("cache_arrived")
                        ):
                            carton.state = "CACHED"
                            carton.location = "OP-BUFFER01"
                        task.pending = True
                        continue
                if task.state == "STARTING":
                    result = await self.capabilities.wms.get_result(
                        session,
                        message_id=task.started_message_id,
                        operation="opening_machine.task.started@v1",
                        operation_id=task.started_operation_id,
                    )
                    if (
                        result.response_code in {"RECORDED", "DUPLICATE"}
                        and result.delivery_status == "DONE"
                    ):
                        task.state = "STARTED"
                    else:
                        task.pending = True
                        continue
                if task.state != "STARTED":
                    task.pending = False
                    continue
                if not ready:
                    continue
                line = lines_by_code.get(task.workline_code)
                positions = self._positions(line)
                device_code = (line.device_bindings or {}).get("ARM01") if line else None
                if not positions or not device_code or self.capabilities.ecs is None:
                    # Keep the original pending flag: it distinguishes legacy recovery.
                    continue
                remaining = {
                    cover: self._remaining_qty(task, cover) for cover in ("UPPER", "LOWER")
                }
                if not any(remaining.values()):
                    if not await self._confirmed_supply(session, task):
                        task.wait_reason = (
                            "ACTION_RESULT_CONFLICT"
                            if task.pending
                            else "LEGACY_SUPPLY_UNCONFIRMED"
                        )
                        continue
                    await self.submit_supply_report(
                        session,
                        task_id=task.task_id,
                        product_code=task.product_code,
                        execution_target_sets=task.execution_target_sets,
                        upper=self._supply_counts(task.upper_processed_qty),
                        lower=self._supply_counts(task.lower_processed_qty),
                        operation_id=str(uuid7()),
                    )
                    continue
                if blocked:
                    continue
                work_carton, cached_carton, hold = await self._station(session, task, opened)
                if hold:
                    task.wait_reason = hold
                    continue
                if getattr(task, "wait_reason", None) in {
                    "BOTH_POSITIONS_OCCUPIED",
                    "CARTON_PRODUCT_MISMATCH",
                    "LOAD_QUANTITY_EXCEEDED",
                    "LEGACY_CACHE_UNCONFIRMED",
                    "LEGACY_SUPPLY_UNCONFIRMED",
                }:
                    task.wait_reason = None
                if work_carton is not None:
                    cover = work_carton.cover_type
                    if work_carton.task_id == task.task_id or not remaining[cover]:
                        continue
                    opening = await session.scalar(
                        select(OpeningAction)
                        .where(
                            OpeningAction.kind == "OPEN_CARTON",
                            OpeningAction.task_id == work_carton.task_id,
                            OpeningAction.carton_id == work_carton.carton_id,
                        )
                        .with_for_update()
                    )
                    key = task.started_operation_id
                    if not opening or not key or not self._matches_stock(opening, work_carton):
                        task.wait_reason = "LEGACY_SUPPLY_UNCONFIRMED"
                        continue
                    reuse = opening.request_data.get("reuse", {})
                    if key in reuse:
                        continue
                    qty = min(remaining[cover], work_carton.available_pcs)
                    opening.request_data = {**opening.request_data, "reuse": {**reuse, key: qty}}
                    work_carton.available_pcs -= qty
                    if not work_carton.available_pcs:
                        work_carton.state = "CONSUMED"
                    setattr(task, f"{cover.lower()}_carton_id", work_carton.carton_id)
                    setattr(
                        task,
                        f"{cover.lower()}_processed_qty",
                        self._processed_qty(task, cover) + qty,
                    )
                    task.pending = True
                    continue
                if cached_carton is not None and remaining[cached_carton.cover_type]:
                    cover_type = cached_carton.cover_type
                    buffer_device_code = (line.device_bindings or {}).get("REMAINING_BUFFER")
                    if not buffer_device_code:
                        task.pending = True
                        continue
                    call_key = f"{task.started_operation_id}:MOVE_BACKWARD:{cover_type}"
                    request = MoveBackward(
                        source=OpeningLocation(
                            location_id="OP-BUFFER01", location_type="WORK_PLATFORM"
                        ),
                    )
                    command = await self.capabilities.ecs.create(
                        session,
                        owner=CommandOwner("opening_machine"),
                        call_key=call_key,
                        device_code=buffer_device_code,
                        timeout_ms=30000,
                        source_event_receipt_id=task.source_event_receipt_id,
                        command=request,
                    )
                    session.add(
                        OpeningAction(
                            id=str(uuid7()),
                            task_id=task.task_id,
                            carton_id=cached_carton.carton_id,
                            kind="MOVE_BACKWARD",
                            sequence_no=0 if cover_type == "UPPER" else 1,
                            state="SENT",
                            action_ref=call_key,
                            command_code=command.command_code,
                            device_code=buffer_device_code,
                            request_data={
                                "target_location": "OP-WORK01",
                                "source_command_code": cached_carton.source_command_code,
                                **request.model_dump(),
                                "issued_at_ms": time_ns() // 1_000_000,
                            },
                            pending=False,
                        )
                    )
                    task.pending = True
                    continue
                # In-flight orders can still settle original receipts after a binding change.
                if not line.device_bindings.get("NG_BUFFER"):
                    task.wait_reason = "ECS_BINDING_INCOMPLETE"
                    continue
                # Iteration order breaks equal deficits in favor of UPPER.
                cover_type = max(remaining, key=remaining.get)
                sequence_no = await session.scalar(
                    select(func.coalesce(func.max(OpeningAction.sequence_no), 0) + 1).where(
                        OpeningAction.task_id == task.task_id, OpeningAction.kind == "PICK_AND_PUT"
                    )
                )
                call_key = f"{task.started_operation_id}:PICK_AND_PUT:{sequence_no}"
                source_location = positions[
                    "UPPER_SOURCE" if cover_type == "UPPER" else "LOWER_SOURCE"
                ]
                request = PickAndPut(
                    start_operation_id=task.started_operation_id,
                    source=PickSource(
                        location_id=source_location,
                        location_type="BIN",
                        bin_type=task.product_code,
                        cover_type=cover_type,
                    ),
                    target=OpeningLocation(
                        location_id=positions["CARTON_INLET"], location_type="BIN"
                    ),
                )
                command = await self.capabilities.ecs.create(
                    session,
                    owner=CommandOwner("opening_machine"),
                    call_key=call_key,
                    device_code=device_code,
                    timeout_ms=30000,
                    source_event_receipt_id=task.source_event_receipt_id,
                    command=request,
                )
                session.add(
                    OpeningAction(
                        id=str(uuid7()),
                        task_id=task.task_id,
                        carton_id=None,
                        kind="PICK_AND_PUT",
                        sequence_no=sequence_no,
                        state="SENT",
                        action_ref=call_key,
                        command_code=command.command_code,
                        device_code=device_code,
                        request_data={**request.model_dump(), "cover_type": cover_type},
                        pending=False,
                    )
                )
                task.pending = True
                continue
            queued = [task for task in tasks if task.state == "QUEUED"]
            for task in queued:
                if not self._ready(task, lines_by_code.get(task.workline_code)):
                    continue
                _, _, task.wait_reason = await self._station(session, task)
                if task.wait_reason:
                    continue
                line = lines_by_code[task.workline_code]
                task.wait_reason = admission_error(
                    line.device_bindings,
                    self.contracts[task.workline_code].completion_device,
                    bound.get(line.id, {}),
                )
                if task.wait_reason:
                    continue
                task.execution_target_sets = task.requested_sets
                operation_id = str(uuid7())
                result = await self.capabilities.wms.send(
                    session,
                    self.task_started(
                        task_id=task.task_id,
                        workline_code=task.workline_code,
                        product_code=task.product_code,
                        task_version=task.task_version,
                        execution_target_sets=task.execution_target_sets,
                        started_at=int(self.capabilities.wms.clock().timestamp() * 1000),
                    ),
                    operation_id=operation_id,
                )
                task.started_operation_id = operation_id
                task.started_message_id = result.message_id
                task.state = "STARTING"
                task.pending = True
            return len(tasks), cursor, ceiling

    @staticmethod
    def _hold_validation(task, pick, reason, reason_code=None):
        task.wait_reason = reason
        task.pending = True
        pick.request_data = {
            **pick.request_data,
            "validation_error": reason,
            "wms_reason_code": reason_code,
        }

    async def _advance_pick(self, session, task, line, pick, command):
        """Join a successful pick and scan with one durable WMS decision."""
        cover = pick.request_data["cover_type"]
        removal = pick.request_data.get("removal_receipt") is not None
        if "validation_error" in pick.request_data:
            task.wait_reason = pick.request_data["validation_error"]
            ng_code = pick.request_data.get("ng_delivery_code")
            if not removal or task.wait_reason != "OUTBOUND_REJECTED" or not ng_code:
                return
            ng = await self.capabilities.ecs.get_command(
                session,
                owner=CommandOwner("opening_machine"),
                command_code=ng_code,
                for_update=True,
            )
            if ng is None or not ng.ack_received or ng.delivery_status != "DONE":
                return
            pick.request_data = {**pick.request_data, "removed": True}
            pick.pending = False
            task.wait_reason = None
            task.pending = True
            return
        # Historical picks stored the provisional raw scan in carton_id.
        barcode = pick.request_data.get("barcode", pick.carton_id)
        validation = pick.request_data.get("validation")
        known_carton = select(OpeningCarton.id).where(
            (OpeningCarton.carton_id == barcode) | (OpeningCarton.barcode == barcode)
        )
        if validation is None and session.get_bind().dialect.name == "postgresql":
            # Different lines lock different worklines. Never wait for a second
            # barcode in the same page: a busy pick stays pending for the next scan.
            if not await session.scalar(
                select(
                    func.pg_try_advisory_xact_lock(
                        func.hashtext(f"opening_machine:outbound:{barcode}")
                    )
                )
            ):
                return
        if await session.scalar(known_carton):
            self._hold_validation(task, pick, "CARTON_ALREADY_REGISTERED")
            return
        # The frozen request is the durable claim, including pre-upgrade requests.
        # An ambiguous pair of existing claims must not open either carton.
        if await session.scalar(
            select(OpeningAction.id).where(
                OpeningAction.kind == "PICK_AND_PUT",
                (
                    (OpeningAction.carton_id == barcode)
                    | (OpeningAction.request_data["barcode"].as_string() == barcode)
                ),
                OpeningAction.id != pick.id,
                # Release only a proven rejection joined to its physical removal.
                (
                    OpeningAction.request_data["removed"].as_boolean().is_not(True)
                    | OpeningAction.request_data["removal_receipt"].as_string().is_(None)
                    | OpeningAction.request_data["validation_error"]
                    .as_string()
                    .is_distinct_from("OUTBOUND_REJECTED")
                ),
                OpeningAction.request_data["validation"]["operation_id"].as_string().is_not(None),
            )
        ):
            self._hold_validation(task, pick, "CARTON_VALIDATION_CONFLICT")
            return
        if validation is None:
            operation_id = str(uuid7())
            reference = await self.capabilities.wms.send(
                session,
                self.carton_validate(
                    task_id=task.task_id,
                    carton_id=barcode,
                    barcode=barcode,
                    expected_cover_type=cover,
                ),
                operation_id=operation_id,
            )
            pick.request_data = {
                **pick.request_data,
                "validation": {"operation_id": operation_id, "message_id": reference.message_id},
            }
            await session.flush()
            return
        result = await self.capabilities.wms.get_result(
            session, operation="opening_machine.carton.validate@v1", **validation
        )
        if result.delivery_status != "DONE":
            if result.delivery_terminal:
                self._hold_validation(task, pick, "OUTBOUND_DELIVERY_FAILED")
            return
        if result.response_code != "DECIDED":
            self._hold_validation(task, pick, "INVALID_OUTBOUND_DECISION")
            return
        data = result.response_data or {}
        if data.get("decision") == "REJECT":
            ng = await self.capabilities.ecs.forward_carton_ng(
                session, trigger_result=TriggerResult(pick.command_code, command.applied_result_id)
            )
            pick.request_data = {**pick.request_data, "ng_delivery_code": ng.command_code}
            self._hold_validation(task, pick, "OUTBOUND_REJECTED", data.get("reason_code"))
            return
        available = data.get("available_pcs")
        carton_id = data.get("carton_id")
        if (
            data.get("decision") != "ALLOW"
            or not isinstance(carton_id, str)
            or not carton_id.strip()
            or len(carton_id) > 128
            or data.get("product_code") != task.product_code
            or data.get("cover_type") != cover
            or data.get("barcode", barcode) != barcode
            or type(available) is not int
            or not 0 < available <= 2**63 - 1
        ):
            self._hold_validation(
                task,
                pick,
                "INVALID_OUTBOUND_DECISION",
                data.get("reason_code"),
            )
            return
        if removal:
            self._hold_validation(task, pick, "REMOVAL_OUTBOUND_CONFLICT")
            return
        if not self._ready(task, line):
            return
        # A scanner reads the raw label. Only the WMS decision assigns the canonical ID.
        if carton_id != barcode:
            if session.get_bind().dialect.name == "postgresql" and not await session.scalar(
                select(
                    func.pg_try_advisory_xact_lock(
                        func.hashtext(f"opening_machine:outbound:{carton_id}")
                    )
                )
            ):
                return
            if await session.scalar(
                select(OpeningCarton.id).where(
                    (OpeningCarton.carton_id == carton_id) | (OpeningCarton.barcode == carton_id)
                )
            ):
                self._hold_validation(task, pick, "CARTON_ALREADY_REGISTERED")
                return
        arm02 = (line.device_bindings or {}).get("ARM02") if line else None
        planned = min(available, self._remaining_qty(task, cover))
        if (
            planned > MAX_LOAD_PCS
            or ceil(planned / self.contracts[task.workline_code].pcs_per_board) > 1000
        ):
            self._hold_validation(task, pick, "LOAD_QUANTITY_EXCEEDED")
            return
        if not arm02 or planned <= 0:
            return
        pick.request_data = {**pick.request_data, "barcode": barcode}
        pick.carton_id = carton_id
        request = OpenCarton(
            task_id=task.task_id,
            carton_id=pick.carton_id,
            product_code=task.product_code,
            cover_type=cover,
            max_get_layers=ceil(planned / self.contracts[task.workline_code].pcs_per_board),
            source_command_code=pick.command_code,
        )
        key = f"OPEN_CARTON:{pick.command_code}"
        opening = await self.capabilities.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=key,
            device_code=arm02,
            timeout_ms=30000,
            source_event_receipt_id=task.source_event_receipt_id,
            trigger_result=TriggerResult(pick.command_code, command.applied_result_id),
            command=request,
        )
        session.add(
            OpeningCarton(
                id=str(uuid7()),
                task_id=task.task_id,
                carton_id=pick.carton_id,
                barcode=barcode,
                product_code=task.product_code,
                cover_type=cover,
                available_pcs=available,
                location="OP-WORK01",
                state="RESERVED",
                source_command_code=pick.command_code,
            )
        )
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task.task_id,
                carton_id=pick.carton_id,
                kind="OPEN_CARTON",
                sequence_no=pick.sequence_no,
                state="SENT",
                action_ref=key,
                command_code=opening.command_code,
                device_code=arm02,
                request_data={
                    **request.model_dump(),
                    "planned_qty": planned,
                    "issued_at_ms": time_ns() // 1_000_000,
                    "report_carton_opened": self.contracts[task.workline_code].report_carton_opened,
                },
                pending=True,
            )
        )
        pick.pending = False
        setattr(task, f"{cover.lower()}_carton_id", pick.carton_id)

    async def _record_outbound(self, session, action, carton, command):
        # The original successful opening settles the whole box once, even if
        # arrival or load registration is still pending. Freeze the reporting
        # choice at command creation so upgrades cannot replay old shipments.
        if "outbound" in action.request_data:
            return
        fact = {"result_id": command.applied_result_id, "outbound_qty": carton.available_pcs}
        if action.request_data.get("report_carton_opened"):
            operation_id = str(uuid7())
            reference = await self.capabilities.wms.send(
                session,
                self.carton_opened(
                    task_id=action.task_id,
                    product_code=carton.product_code,
                    carton_id=carton.carton_id,
                    cover_type=carton.cover_type,
                    command_code=command.command_code,
                    outbound_qty=carton.available_pcs,
                ),
                operation_id=operation_id,
            )
            fact.update(operation_id=operation_id, message_id=reference.message_id)
        action.request_data = {**action.request_data, "outbound": fact}

    async def _advance_completed_task(self, session, task, line) -> None:
        """Forward one accepted WMS completion and release the line after ECS success."""
        action = await session.scalar(
            select(OpeningAction)
            .where(OpeningAction.task_id == task.task_id, OpeningAction.kind == "TASK_COMPLETED")
            .with_for_update()
        )
        ecs = getattr(self.capabilities, "ecs", None)
        if action is None:
            if ecs is None or not self._ready(task, line):
                return
            device_code = self.contracts[task.workline_code].completion_device
            operation_id = task.completed_operation_id
            if ecs is None or not device_code or not operation_id:
                task.pending = True
                return
            request = TaskCompleted(
                task_id=task.task_id,
                product_code=task.product_code,
                notice_operation_id=operation_id,
            )
            call_key = f"TASK_COMPLETED:{operation_id}"
            command = await ecs.create(
                session,
                owner=CommandOwner("opening_machine"),
                call_key=call_key,
                device_code=device_code,
                timeout_ms=30000,
                source_event_receipt_id=task.source_event_receipt_id,
                command=request,
            )
            session.add(
                OpeningAction(
                    id=str(uuid7()),
                    task_id=task.task_id,
                    carton_id=None,
                    kind="TASK_COMPLETED",
                    sequence_no=0,
                    state="SENT",
                    action_ref=call_key,
                    command_code=command.command_code,
                    device_code=device_code,
                    request_data=request.model_dump(),
                    pending=False,
                )
            )
            task.pending = True
            return
        if action.state == "APPLIED":
            action.pending = False
            task.pending = False
            return
        if ecs is None:
            task.pending = True
            return
        command = await ecs.get_command(
            session,
            owner=CommandOwner("opening_machine"),
            command_code=action.command_code,
            for_update=True,
        )
        if command is not None and getattr(command, "needs_reconciliation", False):
            task.wait_reason = "CLOSE_RESULT_CONFLICT"
            task.pending = True
            return
        if command is None or command.result is None:
            task.pending = True
            return
        result_status = command.result.get("result")
        if result_status == "SUCCESS":
            task.wait_reason = None
            action.state = "APPLIED"
            action.pending = False
            task.pending = False
        elif result_status == "FAILED":
            action.state = "FAILED"
            task.wait_reason = "TASK_COMPLETED_FAILED"
            task.pending = True
        else:
            task.pending = True

    async def _notify_failed_action(self, session, task, action, command):
        """Report a proven action failure without stopping the task."""
        if self.capabilities.ecs is None:
            return
        call_key = f"EXCEPTION_NOTIFY:{action.command_code}"
        existing = await session.scalar(
            select(OpeningAction).where(
                OpeningAction.task_id == task.task_id,
                OpeningAction.kind == "EXCEPTION_NOTIFY",
                OpeningAction.request_data["source_command_code"].as_string()
                == action.command_code,
            )
        )
        if existing is not None:
            return
        model = ExceptionNotify(
            exception_code=f"{action.kind}_FAILED",
            action_required="MANUAL_CHECK",
            source_command_code=action.command_code,
        )
        notified = await self.capabilities.ecs.create(
            session,
            owner=CommandOwner("opening_machine"),
            call_key=call_key,
            device_code=action.device_code,
            timeout_ms=0,
            command=model,
        )
        session.add(
            OpeningAction(
                id=str(uuid7()),
                task_id=task.task_id,
                carton_id=action.carton_id,
                kind="EXCEPTION_NOTIFY",
                sequence_no=action.sequence_no,
                state="SENT",
                action_ref=call_key,
                command_code=notified.command_code,
                device_code=action.device_code,
                request_data=model.model_dump(),
                pending=False,
            )
        )


def build_service(capabilities):
    raise RuntimeError("OpeningMachineService must be assembled by composition")
