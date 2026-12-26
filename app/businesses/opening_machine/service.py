import logging
from math import ceil

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses._shared.exception_notify import ExceptionNotify
from app.core.identifiers import uuid7
from app.diagnostics import log_exception
from app.integrations.ecs_command import CommandOwner, TriggerResult, UnsupportedEcsCommand
from app.models import WorkLine

from .definition import POSITION_ROLES
from .ecs_command import (
    CartonLoadRequest,
    MoveBackward,
    OpeningLocation,
    PickAndPut,
    TaskCompleted,
)
from .models import OpeningAction, OpeningCarton, OpeningSupplyEntry, OpeningTask

logger = logging.getLogger(__name__)


class OpeningMachineService:
    """Placeholder service until the independent business tables are designed."""

    def __init__(self, capabilities, task_started, task_supply_report=None):
        self.capabilities = capabilities
        self.task_started = task_started
        self.task_supply_report = task_supply_report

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

    async def scan_pending(self, *, limit: int = 100) -> int:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self.capabilities.session_factory() as session, session.begin():
            candidates = (
                await session.execute(
                    select(OpeningTask.id, OpeningTask.workline_code)
                    .where(OpeningTask.pending.is_(True))
                    .order_by(OpeningTask.id)
                    .limit(limit)
                )
            ).all()
            if not candidates:
                return 0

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
            tasks = (
                await session.scalars(
                    select(OpeningTask)
                    .where(
                        OpeningTask.id.in_([row.id for row in candidates]),
                        OpeningTask.pending.is_(True),
                    )
                    .order_by(OpeningTask.id)
                    .with_for_update()
                )
            ).all()
            for task in tasks:
                if task.state == "COMPLETED":
                    await self._advance_completed_task(
                        session, task, lines_by_code.get(task.workline_code)
                    )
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
                    if not (
                        report_result.delivery_status == "DONE"
                        and report_result.response_code in {"RECORDED", "DUPLICATE"}
                    ):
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
                    for entry in entries:
                        entry.pending = False
                    task.pending = False
                    continue
                action = None
                trigger_result = None
                move_arrived = False
                ecs = getattr(self.capabilities, "ecs", None)
                if ecs is not None and hasattr(ecs, "get_command"):
                    action = await session.scalar(
                        select(OpeningAction)
                        .where(
                            OpeningAction.task_id == task.task_id,
                            OpeningAction.kind.in_(
                                (
                                    "PICK_AND_PUT",
                                    "OPEN_CARTON",
                                    "CARTON_LOAD_REQUEST",
                                    "MOVE_BACKWARD",
                                )
                            ),
                            OpeningAction.state.in_(("SENT", "APPLIED")),
                        )
                        .order_by(OpeningAction.sequence_no.desc())
                    )
                if action is not None:
                    action_kind = getattr(action, "kind", "PICK_AND_PUT")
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
                    )
                    if command is None or command.result is None:
                        task.pending = True
                        continue
                    result_status = command.result.get("result")
                    if result_status not in {"SUCCESS", "FAILED"}:
                        task.pending = True
                        continue
                    action.state = "APPLIED" if result_status == "SUCCESS" else "FAILED"
                    if action.state == "FAILED":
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
                    if action_kind == "MOVE_BACKWARD":
                        # MOVE_BACKWARD Result only confirms the command. The carton
                        # remains pending until the matching CARTON_ARRIVED event
                        # changes its business location to OP-WORK01.
                        moved_carton = await session.scalar(
                            select(OpeningCarton).where(OpeningCarton.carton_id == action.carton_id)
                        )
                        if moved_carton is None or moved_carton.location != "OP-WORK01":
                            task.pending = True
                            continue
                        task.pending = True
                        if hasattr(action, "pending"):
                            action.pending = False
                        move_arrived = True
                    elif action_kind == "CARTON_LOAD_REQUEST":
                        carton = await session.scalar(
                            select(OpeningCarton)
                            .where(OpeningCarton.carton_id == action.carton_id)
                            .with_for_update()
                        )
                        planned_qty = (action.request_data or {}).get("planned_qty")
                        if carton is None or type(planned_qty) is not int:
                            task.pending = True
                            continue
                        if carton.available_pcs < planned_qty:
                            task.pending = True
                            continue
                        carton.available_pcs -= planned_qty
                        carton.state = "CONSUMED" if carton.available_pcs == 0 else "AT_WORK"
                        processed_attr = (
                            f"{action.request_data['cover_type'].lower()}_processed_qty"
                        )
                        setattr(
                            task, processed_attr, getattr(task, processed_attr, 0) + planned_qty
                        )
                        action.pending = False
                        task.pending = not (
                            self._remaining_qty(task, "UPPER") == 0
                            and self._remaining_qty(task, "LOWER") == 0
                        )
                        continue
                    else:
                        task.pending = True
                    if action.carton_id is None or (
                        action_kind == "MOVE_BACKWARD" and not move_arrived
                    ):
                        continue
                    if action_kind != "MOVE_BACKWARD":
                        trigger_result = TriggerResult(
                            command.command_code, command.applied_result_id
                        )
                if task.state == "STARTING":
                    result = await self.capabilities.wms.get_result(
                        session,
                        message_id=task.started_message_id,
                        operation="opening_machine.task.started@v1",
                        operation_id=task.started_operation_id,
                    )
                    if result.response_code == "RECORDED" and result.delivery_status == "DONE":
                        task.state = "STARTED"
                    else:
                        task.pending = True
                        continue
                if task.state != "STARTED":
                    task.pending = False
                    continue
                line = lines_by_code.get(task.workline_code)
                positions = self._positions(line)
                device_code = (line.device_bindings or {}).get("ARM01") if line else None
                if not positions or not device_code:
                    task.pending = True
                    continue
                if self.capabilities.ecs is None:
                    task.pending = True
                    continue
                cover_type = "UPPER" if task.upper_carton_id is None else "LOWER"
                work_carton = await session.scalar(
                    select(OpeningCarton)
                    .where(
                        OpeningCarton.product_code == task.product_code,
                        OpeningCarton.cover_type == cover_type,
                        OpeningCarton.location == "OP-WORK01",
                        OpeningCarton.state == "AT_WORK",
                        OpeningCarton.available_pcs > 0,
                    )
                    .order_by(OpeningCarton.id)
                    .with_for_update()
                )
                if work_carton is not None:
                    if cover_type == "UPPER":
                        task.upper_carton_id = work_carton.carton_id
                    else:
                        task.lower_carton_id = work_carton.carton_id
                    planned_qty = min(
                        work_carton.available_pcs, self._remaining_qty(task, cover_type)
                    )
                    if planned_qty <= 0:
                        task.pending = not (
                            self._remaining_qty(task, "UPPER") == 0
                            and self._remaining_qty(task, "LOWER") == 0
                        )
                        continue
                    arm02_code = (line.device_bindings or {}).get("ARM02")
                    if not arm02_code:
                        task.pending = True
                        continue
                    source_command_code = (
                        getattr(work_carton, "source_command_code", None) or task.task_id
                    )
                    request = CartonLoadRequest(
                        task_id=task.task_id,
                        carton_id=work_carton.carton_id,
                        product_code=work_carton.product_code,
                        cover_type=cover_type,
                        planned_qty=planned_qty,
                        max_get_layers=ceil(planned_qty / 2),
                        source_command_code=source_command_code,
                    )
                    call_key = (
                        f"{task.task_id}:CARTON_LOAD_REQUEST:{work_carton.carton_id}:{planned_qty}"
                    )
                    ecs_command_model = request
                    try:
                        command = await self.capabilities.ecs.create(
                            session,
                            owner=CommandOwner("opening_machine"),
                            call_key=call_key,
                            device_code=arm02_code,
                            timeout_ms=30000,
                            source_event_receipt_id=task.source_event_receipt_id,
                            trigger_result=trigger_result,
                            command=request,
                        )
                    except UnsupportedEcsCommand:
                        ecs_command_model = request.as_open_carton()
                        command = await self.capabilities.ecs.create(
                            session,
                            owner=CommandOwner("opening_machine"),
                            call_key=call_key,
                            device_code=arm02_code,
                            timeout_ms=30000,
                            source_event_receipt_id=task.source_event_receipt_id,
                            trigger_result=trigger_result,
                            command=ecs_command_model,
                        )
                    next_sequence = await session.scalar(
                        select(func.coalesce(func.max(OpeningAction.sequence_no), 0) + 1).where(
                            OpeningAction.task_id == task.task_id,
                            OpeningAction.kind == "CARTON_LOAD_REQUEST",
                        )
                    )
                    session.add(
                        OpeningAction(
                            id=str(uuid7()),
                            task_id=task.task_id,
                            carton_id=work_carton.carton_id,
                            kind="CARTON_LOAD_REQUEST",
                            sequence_no=next_sequence,
                            state="SENT",
                            action_ref=call_key,
                            command_code=command.command_code,
                            device_code=arm02_code,
                            request_data={
                                **request.model_dump(),
                                "ecs_command_type": type(ecs_command_model).__name__,
                            },
                            pending=False,
                        )
                    )
                    task.pending = True
                    continue
                cached_carton = await session.scalar(
                    select(OpeningCarton)
                    .where(
                        OpeningCarton.product_code == task.product_code,
                        OpeningCarton.cover_type == cover_type,
                        OpeningCarton.location == "OP-BUFFER01",
                        OpeningCarton.state == "CACHED",
                        OpeningCarton.available_pcs > 0,
                    )
                    .order_by(OpeningCarton.id)
                    .with_for_update()
                )
                if cached_carton is not None:
                    buffer_device_code = (line.device_bindings or {}).get("REMAINING_BUFFER")
                    if not buffer_device_code:
                        task.pending = True
                        continue
                    call_key = f"{task.task_id}:MOVE_BACKWARD:{cached_carton.carton_id}"
                    request = MoveBackward(
                        carton_id=cached_carton.carton_id,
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
                            request_data=request.model_dump(),
                            pending=False,
                        )
                    )
                    task.pending = True
                    continue
                occupied_carton = await session.scalar(
                    select(OpeningCarton)
                    .where(
                        OpeningCarton.product_code == task.product_code,
                        OpeningCarton.location == "OP-WORK01",
                        OpeningCarton.state == "AT_WORK",
                        OpeningCarton.available_pcs > 0,
                    )
                    .order_by(OpeningCarton.id)
                    .with_for_update()
                )
                if occupied_carton is not None:
                    # The first cover's tail must be physically pushed to
                    # OP-BUFFER01 before the second cover can occupy OP-WORK01.
                    task.pending = True
                    continue
                if task.upper_carton_id is None:
                    cover_type, sequence_no = "UPPER", 1
                elif task.lower_carton_id is None:
                    cover_type, sequence_no = "LOWER", 2
                else:
                    if task.supply_report_operation_id is None:
                        execution_target_sets = task.execution_target_sets or task.requested_sets
                        await self.submit_supply_report(
                            session,
                            task_id=task.task_id,
                            product_code=task.product_code,
                            execution_target_sets=execution_target_sets,
                            upper={
                                "drawn_pcs": task.upper_processed_qty,
                                "success_pcs": task.upper_processed_qty,
                                "ng_pcs": 0,
                            },
                            lower={
                                "drawn_pcs": task.lower_processed_qty,
                                "success_pcs": task.lower_processed_qty,
                                "ng_pcs": 0,
                            },
                            operation_id=str(uuid7()),
                        )
                    else:
                        task.pending = False
                    continue
                call_key = f"{task.task_id}:PICK_AND_PUT:{cover_type}"
                source_location = positions[
                    "UPPER_SOURCE" if cover_type == "UPPER" else "LOWER_SOURCE"
                ]
                request = PickAndPut(
                    cover_type=cover_type,
                    start_operation_id=task.started_operation_id,
                    source=OpeningLocation(location_id=source_location, location_type="BIN"),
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
                    trigger_result=trigger_result,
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
                        request_data=request.model_dump(),
                        pending=False,
                    )
                )
                task.pending = True
                continue
            queued = [task for task in tasks if task.state == "QUEUED"]
            for task in queued:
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
            return len(tasks)

    async def _advance_completed_task(self, session, task, line) -> None:
        """Forward one accepted WMS completion and release the line after ECS success."""
        action = await session.scalar(
            select(OpeningAction)
            .where(OpeningAction.task_id == task.task_id, OpeningAction.kind == "TASK_COMPLETED")
            .with_for_update()
        )
        ecs = getattr(self.capabilities, "ecs", None)
        if action is None:
            device_code = (line.device_bindings or {}).get("REMAINING_BUFFER") if line else None
            operation_id = task.completed_operation_id
            if ecs is None or not device_code or not operation_id:
                task.pending = True
                return
            request = TaskCompleted(
                task_id=task.task_id,
                product_code=task.product_code,
                notice_operation_id=operation_id,
            )
            call_key = f"{task.task_id}:TASK_COMPLETED:{operation_id}"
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
        )
        if command is None or command.result is None:
            task.pending = True
            return
        result_status = command.result.get("result")
        if result_status == "SUCCESS":
            action.state = "APPLIED"
            action.pending = False
            task.pending = False
        elif result_status == "FAILED":
            action.state = "FAILED"
            task.pending = True
        else:
            task.pending = True

    async def _notify_failed_action(self, session, task, action, command):
        """Report a proven action failure without stopping the task."""
        if self.capabilities.ecs is None:
            return
        call_key = f"{task.task_id}:EXCEPTION_NOTIFY:{action.action_ref}"
        existing = await session.scalar(
            select(OpeningAction).where(OpeningAction.action_ref == call_key)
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
