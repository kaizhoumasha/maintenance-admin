import logging

from sqlalchemy import select

from app.businesses._shared.exception_notify import ExceptionNotify
from app.core.identifiers import uuid7
from app.diagnostics import log_exception
from app.integrations.ecs_command import CommandOwner, TriggerResult
from app.models import WorkLine

from .definition import POSITION_ROLES
from .ecs_command import OpeningLocation, PickAndPut
from .models import OpeningAction, OpeningTask

logger = logging.getLogger(__name__)


class OpeningMachineService:
    """Placeholder service until the independent business tables are designed."""

    def __init__(self, capabilities, task_started):
        self.capabilities = capabilities
        self.task_started = task_started

    @staticmethod
    def _positions(line):
        bindings = line.position_bindings if line else {}
        positions = {key: bindings.get(key) for key, _ in POSITION_ROLES}
        if any(not value for value in positions.values()):
            return None
        return positions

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
                action = None
                trigger_result = None
                ecs = getattr(self.capabilities, "ecs", None)
                if ecs is not None and hasattr(ecs, "get_command"):
                    action = await session.scalar(
                        select(OpeningAction)
                        .where(
                            OpeningAction.task_id == task.task_id,
                            OpeningAction.kind == "PICK_AND_PUT",
                            OpeningAction.state.in_(("SENT", "APPLIED")),
                        )
                        .order_by(OpeningAction.sequence_no.desc())
                    )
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
                    task.pending = True
                    if action.carton_id is None:
                        continue
                    trigger_result = TriggerResult(command.command_code, command.applied_result_id)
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
                if task.upper_carton_id is None:
                    cover_type, sequence_no = "UPPER", 1
                elif task.lower_carton_id is None:
                    cover_type, sequence_no = "LOWER", 2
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
                task.execution_target_sets = task.requested_sets + task.requested_sets % 2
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
