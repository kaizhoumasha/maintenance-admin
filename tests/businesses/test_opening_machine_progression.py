from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.businesses.opening_machine.contract import LineContract
from app.businesses.opening_machine.ecs_event.scan_completed import (
    ScanCompletedData,
    scan_completed,
)
from app.businesses.opening_machine.models import OpeningCarton
from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
from app.businesses.opening_machine.service import OpeningMachineService
from app.integrations.ecs_command import UnsupportedEcsCommand


def _service(*args):
    return OpeningMachineService(
        *args,
        contracts={
            "OPEN-LINE-01": LineContract(
                completion_device="OP-BUFFER01",
                pcs_per_board=2,
                load_contract="OPEN_ONLY_THEN_LOAD_RESULT_AFTER_TRANSFER",
                exception_notify=True,
            )
        },
    )


class _Session:
    def __init__(self, task, *, line=None, action=None):
        self.task = task
        self.line = line or SimpleNamespace(
            line_code="OPEN-LINE-01", device_bindings={}, position_bindings={}
        )
        self.line.device_bindings = {
            "ARM01": "OP-ARM01",
            "ARM02": "OP-ARM02",
            "CARTON_SCAN": "OP-STATION_SCAN1",
            "NG_BUFFER": "OP-NG",
            "WORK": "OP-WORK01",
            "REMAINING_BUFFER": "OP-BUFFER01",
            **self.line.device_bindings,
        }
        self.action = action
        self.added = []
        self._scalar_calls = 0

    def begin_nested(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self

    async def execute(self, query):
        return SimpleNamespace(
            all=lambda: [SimpleNamespace(id=self.task.task_id, workline_code="OPEN-LINE-01")]
        )

    async def scalars(self, query):
        if query.column_descriptions[0]["name"] == "workline_code":
            return SimpleNamespace(all=lambda: [])
        if query.column_descriptions[0]["name"] == "OpeningAction":
            action = await self.scalar(query)
            return SimpleNamespace(all=lambda: [action] if action else [])
        if query.column_descriptions[0]["name"] == "WorkLine":
            return [self.line] if self.line is not None else []
        return SimpleNamespace(all=lambda: [self.task])

    async def scalar(self, query):
        self._scalar_calls += 1
        return self.action if self._scalar_calls == 1 else None

    def add(self, value):
        self.added.append(value)


@pytest.mark.asyncio
async def test_scan_pending_selects_queued_task_and_sends_started_intent():
    task = SimpleNamespace(
        task_id="OPEN-001",
        workline_code="OPEN-LINE-01",
        product_code="548",
        task_version=1,
        requested_sets=5,
        execution_target_sets=None,
        state="QUEUED",
        pending=True,
        started_operation_id=None,
        started_message_id=None,
    )
    sent = {}

    async def send(session, payload, *, operation_id):
        sent.update(payload=payload, operation_id=operation_id)
        return SimpleNamespace(message_id=42)

    wms = SimpleNamespace(
        send=send,
        clock=lambda: datetime(2026, 11, 28, tzinfo=UTC),
    )
    service = _service(
        SimpleNamespace(session_factory=lambda: _Session(task), wms=wms), TaskStarted
    )

    assert await service.scan_pending() == 1
    assert task.state == "STARTING"
    assert task.execution_target_sets == 5
    assert task.pending is True
    assert task.started_message_id == 42
    assert sent["payload"].task_id == "OPEN-001"
    assert sent["payload"].execution_target_sets == 5


def test_opening_machine_reads_all_declared_position_bindings():
    line = SimpleNamespace(
        position_bindings={
            "UPPER_SOURCE": "STATION_A",
            "LOWER_SOURCE": "STATION_B",
            "CARTON_INLET": "STATION_INPUT01",
            "CARTON_SCAN": "STATION_SCAN1",
            "WORK_POSITION": "OP-WORK01",
            "REMAINING_BUFFER": "OP-BUFFER01",
            "NG_BUFFER": "STATION_NGBUFFER1",
        }
    )

    assert OpeningMachineService._positions(line) == line.position_bindings
    assert OpeningMachineService._positions(SimpleNamespace(position_bindings={})) is None


@pytest.mark.parametrize("follow_up", [False, True])
async def test_scan_pending_reads_positions_into_pick_and_put_intent(follow_up):
    task = SimpleNamespace(
        task_id="OPEN-002",
        workline_code="OPEN-LINE-01",
        product_code="548",
        task_version=1,
        requested_sets=2,
        execution_target_sets=2,
        state="STARTED",
        pending=True,
        started_operation_id="start-op",
        started_message_id=42,
        source_event_receipt_id=101,
        upper_carton_id="U001" if follow_up else None,
        upper_processed_qty=2 if follow_up else 0,
        lower_carton_id=None,
    )
    line = SimpleNamespace(
        line_code=task.workline_code,
        device_bindings={"ARM01": "OP-ARM01"},
        position_bindings={
            "UPPER_SOURCE": "STATION_A",
            "LOWER_SOURCE": "STATION_B",
            "CARTON_INLET": "STATION_INPUT01",
            "CARTON_SCAN": "STATION_SCAN1",
            "WORK_POSITION": "OP-WORK01",
            "REMAINING_BUFFER": "OP-BUFFER01",
            "NG_BUFFER": "STATION_NGBUFFER1",
        },
    )
    session = _Session(task, line=line)
    sent = {}

    async def create(session, **kwargs):
        sent.update(kwargs)
        return SimpleNamespace(command_code="cmd-1")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(
                create=create,
                get_command=lambda *args, **kwargs: _async_value(
                    SimpleNamespace(
                        command_code="upper",
                        applied_result_id="upper-result",
                        result={"result": "SUCCESS"},
                    )
                ),
            ),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert sent["device_code"] == "OP-ARM01"
    assert sent["source_event_receipt_id"] == 101
    assert sent["trigger_result"] is None
    assert sent["command"].source.location_id == ("STATION_B" if follow_up else "STATION_A")
    assert sent["command"].target.location_id == "STATION_INPUT01"
    assert "carton_id" not in sent["command"].model_dump()


@pytest.mark.asyncio
async def test_scan_completed_preserves_raw_barcode_until_wms_assigns_carton_id():
    action = SimpleNamespace(
        id="action-1",
        task_id="OPEN-002",
        kind="PICK_AND_PUT",
        state="SENT",
        carton_id=None,
        command_code="cmd-1",
        device_code="OP-ARM01",
        request_data={"cover_type": "UPPER"},
    )
    task = SimpleNamespace(
        task_id="OPEN-002", state="STARTED", upper_carton_id=None, lower_carton_id=None
    )

    session = SimpleNamespace(scalar=AsyncMock(side_effect=[action.task_id, task, action]))

    notes = []
    ctx = SimpleNamespace(
        session=session,
        device_code="OP-STATION_SCAN1",
        device_role="CARTON_SCAN",
        binding=SimpleNamespace(
            device_bindings={"ARM01": "OP-ARM01", "CARTON_SCAN": "OP-STATION_SCAN1"},
            position_bindings={"CARTON_SCAN": "STATION_SCAN1"},
        ),
        work_line_id=1,
        note=lambda *args, **kwargs: notes.append(args),
    )
    await scan_completed(
        ctx,
        ScanCompletedData(location="STATION_SCAN1", barcode="U001", source_command_code="cmd-1"),
    )

    assert action.carton_id is None
    assert action.request_data["barcode"] == "U001"
    assert task.upper_carton_id is None
    assert notes == []


@pytest.mark.parametrize("state,arm01", [("FAILED", "OP-ARM01"), ("SENT", "OTHER-ARM01")])
async def test_scan_completed_requires_active_action_from_bound_arm01(state, arm01):
    action = SimpleNamespace(
        id="action-1",
        task_id="OPEN-002",
        kind="PICK_AND_PUT",
        state=state,
        carton_id=None,
        command_code="cmd-1",
        device_code="OP-ARM01",
        request_data={"cover_type": "UPPER"},
    )
    notes = []

    task = SimpleNamespace(state="STARTED")
    ctx = SimpleNamespace(
        session=SimpleNamespace(scalar=AsyncMock(side_effect=[action.task_id, task, action])),
        device_code="OP-ARM02",
        binding=SimpleNamespace(device_bindings={"ARM01": arm01}),
        work_line_id=1,
        note=lambda *args, **kwargs: notes.append(args),
    )
    await scan_completed(
        ctx,
        ScanCompletedData(location="STATION_SCAN1", barcode="U001", source_command_code="cmd-1"),
    )

    assert action.carton_id is None
    assert notes == [("OPENING_ACTION_NOT_ELIGIBLE",)]


@pytest.mark.asyncio
async def test_scan_pending_waits_for_pick_result_before_next_cover():
    task = SimpleNamespace(
        task_id="OPEN-003",
        workline_code="OPEN-LINE-01",
        product_code="548",
        task_version=1,
        requested_sets=2,
        execution_target_sets=2,
        state="STARTED",
        pending=True,
        started_operation_id="start-op",
        started_message_id=42,
        upper_carton_id=None,
        lower_carton_id=None,
    )
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="PICK_AND_PUT",
        state="SENT",
        command_code="cmd-1",
        sequence_no=1,
        carton_id=None,
        action_ref="OPEN-003:PICK",
        device_code="OP-ARM01",
    )
    session = _Session(task, action=action)
    command = SimpleNamespace(result=None)
    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(
                get_command=lambda *args, **kwargs: _async_value(command),
            ),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert task.pending is True


class _CartonProgressSession(_Session):
    def __init__(self, task, line, *cartons, first_carton=None, next_sequence=None):
        super().__init__(task, line=line)
        self.cartons = list(cartons)
        self.first_carton = first_carton
        self.next_sequence = next_sequence
        self._scalar_calls = 0

    async def scalar(self, query):
        self._scalar_calls += 1
        if self.next_sequence is not None and "max(" in str(query):
            return self.next_sequence
        # First call checks an active action. Subsequent carton lookups follow
        # the work-position-before-cache ordering in scan_pending.
        if self._scalar_calls == 1:
            return self.first_carton
        return self.cartons.pop(0) if self.cartons else None


def _progress_task(task_id="OPEN-CACHE-001"):
    return SimpleNamespace(
        task_id=task_id,
        workline_code="OPEN-LINE-01",
        product_code="548",
        task_version=1,
        requested_sets=2,
        execution_target_sets=2,
        state="STARTED",
        pending=True,
        started_operation_id="start-op",
        started_message_id=42,
        source_event_receipt_id=101,
        upper_carton_id=None,
        lower_carton_id=None,
    )


def _progress_line(task):
    return SimpleNamespace(
        line_code=task.workline_code,
        device_bindings={"ARM01": "OP-ARM01", "REMAINING_BUFFER": "OP-BUFFER01"},
        position_bindings={
            "UPPER_SOURCE": "STATION_A",
            "LOWER_SOURCE": "STATION_B",
            "CARTON_INLET": "STATION_INPUT01",
            "CARTON_SCAN": "STATION_SCAN1",
            "WORK_POSITION": "OP-WORK01",
            "REMAINING_BUFFER": "OP-BUFFER01",
            "NG_BUFFER": "STATION_NGBUFFER1",
        },
    )


@pytest.mark.asyncio
async def test_scan_pending_moves_cached_carton_after_work_position_is_empty():
    task = _progress_task()
    line = _progress_line(task)
    cached = OpeningCarton(
        id="carton-row-1",
        carton_id="CACHED-001",
        task_id="OLD-TASK",
        product_code="548",
        cover_type="UPPER",
        barcode="BC-001",
        available_pcs=10,
        location="OP-BUFFER01",
        state="CACHED",
    )
    cached.source_command_code = "load-cmd-1"
    owner = _progress_task(cached.task_id)
    owner.upper_processed_qty = 2
    load = SimpleNamespace(
        id="load-1",
        task_id=owner.task_id,
        state="APPLIED",
        command_code=cached.source_command_code,
        pending=False,
        request_data=dict(
            task_id=owner.task_id,
            carton_id=cached.carton_id,
            product_code=owner.product_code,
            cover_type=cached.cover_type,
            planned_qty=2,
        ),
    )

    class CacheSession(_CartonProgressSession):
        async def scalar(self, query):
            if query.column_descriptions[0]["name"] == "OpeningTask":
                return owner
            if query.column_descriptions[0]["name"] == "OpeningAction" and self._scalar_calls:
                return load
            return await super().scalar(query)

    session = CacheSession(task, line, None, cached)
    result = SimpleNamespace(
        task_type="CARTON_LOAD_REQUEST", needs_reconciliation=False, result={"result": "SUCCESS"}
    )
    created = {}

    async def create(session, **kwargs):
        created.update(kwargs)
        return SimpleNamespace(command_code="move-cmd-1")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create, get_command=AsyncMock(return_value=result)),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert created["device_code"] == "OP-BUFFER01"
    assert "carton_id" not in created["command"].model_dump()
    assert created["command"].source.location_id == "OP-BUFFER01"
    action = next(
        value for value in session.added if getattr(value, "kind", None) == "MOVE_BACKWARD"
    )
    assert action.carton_id == "CACHED-001"
    assert action.sequence_no == 0
    assert task.pending is True


@pytest.mark.asyncio
async def test_scan_pending_does_not_request_arm01_when_work_carton_is_available():
    task = _progress_task("OPEN-WORK-001")
    line = _progress_line(task)
    work_carton = OpeningCarton(
        id="carton-row-2",
        carton_id="WORK-001",
        task_id="OLD-TASK",
        product_code="548",
        cover_type="UPPER",
        barcode="BC-002",
        available_pcs=8,
        location="OP-WORK01",
        state="AT_WORK",
    )
    session = _CartonProgressSession(task, line, first_carton=work_carton, next_sequence=1)
    created = []

    async def create(session, **kwargs):
        created.append(kwargs)
        return SimpleNamespace(command_code="unexpected")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    (request,) = created
    assert request["device_code"] == "OP-ARM02"
    assert request["command"].carton_id == "WORK-001"
    assert task.upper_carton_id == "WORK-001"


@pytest.mark.asyncio
async def test_scan_pending_sends_carton_load_request_with_exact_plan():
    task = _progress_task("OPEN-LOAD-001")
    task.upper_qty = 5
    task.upper_processed_qty = 0
    line = _progress_line(task)
    line.device_bindings["ARM02"] = "OP-ARM02"
    work_carton = OpeningCarton(
        id="carton-row-load",
        carton_id="WORK-LOAD-001",
        task_id="OLD-TASK",
        product_code="548",
        cover_type="UPPER",
        barcode="BC-LOAD-001",
        available_pcs=12,
        location="OP-WORK01",
        source_command_code="pick-cmd-1",
        state="AT_WORK",
    )

    session = _CartonProgressSession(task, line, first_carton=work_carton, next_sequence=1)
    created = {}

    async def create(session, **kwargs):
        created.update(kwargs)
        return SimpleNamespace(command_code="load-cmd-1")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert created["device_code"] == "OP-ARM02"
    assert created["command"].planned_qty == 5
    assert created["command"].max_get_layers == 3
    assert created["command"].source_command_code == "pick-cmd-1"
    assert (
        next(
            value
            for value in session.added
            if getattr(value, "kind", None) == "CARTON_LOAD_REQUEST"
        ).request_data["planned_qty"]
        == 5
    )


@pytest.mark.asyncio
async def test_carton_load_request_uses_next_sequence_for_repeated_loads():
    task = _progress_task("OPEN-LOAD-SEQUENCE")
    task.upper_qty = 10
    task.upper_processed_qty = 0
    line = _progress_line(task)
    line.device_bindings["ARM02"] = "OP-ARM02"
    work_carton = OpeningCarton(
        id="carton-row-sequence",
        carton_id="WORK-SEQUENCE",
        task_id="OLD-TASK",
        product_code="548",
        cover_type="UPPER",
        barcode="BC-SEQUENCE",
        available_pcs=12,
        location="OP-WORK01",
        state="AT_WORK",
    )
    session = _CartonProgressSession(task, line, first_carton=work_carton, next_sequence=3)

    async def create(session, **kwargs):
        return SimpleNamespace(command_code="load-sequence")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    action = next(
        value for value in session.added if getattr(value, "kind", None) == "CARTON_LOAD_REQUEST"
    )
    assert action.sequence_no == 3


@pytest.mark.asyncio
async def test_unsupported_load_cannot_reopen_an_already_open_carton():
    task = _progress_task("OPEN-LOAD-LEGACY")
    task.upper_qty = 5
    line = _progress_line(task)
    line.device_bindings["ARM02"] = "OP-ARM02"
    carton = OpeningCarton(
        id="carton-row-legacy",
        carton_id="WORK-LEGACY",
        task_id="OLD-TASK",
        product_code="548",
        cover_type="UPPER",
        barcode="BC-LEGACY",
        available_pcs=5,
        location="OP-WORK01",
        state="AT_WORK",
    )
    session = _CartonProgressSession(task, line, first_carton=carton, next_sequence=1)
    commands = []

    async def create(session, **kwargs):
        commands.append(kwargs["command"])
        if len(commands) == 1:
            raise UnsupportedEcsCommand("legacy route only accepts OPEN_CARTON")
        return SimpleNamespace(command_code="legacy-open-carton")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert [type(command).__name__ for command in commands] == ["CartonLoadRequest"]
    assert task.wait_reason == "LOAD_COMMAND_UNSUPPORTED"
    assert task.pending and not session.added


@pytest.mark.asyncio
@pytest.mark.parametrize("target,settled", [(5, 5), (2, 0)])
async def test_carton_load_result_respects_remaining_demand(target, settled):
    task = _progress_task("OPEN-LOAD-002")
    task.upper_qty = target
    task.upper_processed_qty = 0
    carton = OpeningCarton(
        id="carton-row-load-2",
        carton_id="WORK-LOAD-002",
        task_id=task.task_id,
        product_code="548",
        cover_type="UPPER",
        barcode="BC-LOAD-002",
        available_pcs=12,
        location="OP-WORK01",
        state="AT_WORK",
    )
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="CARTON_LOAD_REQUEST",
        state="SENT",
        carton_id=carton.carton_id,
        command_code="load-cmd-2",
        sequence_no=1,
        action_ref="OPEN-LOAD-002:CARTON_LOAD_REQUEST:WORK-LOAD-002:5",
        device_code="OP-ARM02",
        request_data={
            "task_id": task.task_id,
            "carton_id": carton.carton_id,
            "product_code": "548",
            "cover_type": "UPPER",
            "planned_qty": 5,
            "max_get_layers": 3,
            "source_command_code": task.task_id,
        },
        pending=False,
    )

    class _LoadResultSession(_Session):
        async def scalar(self, query):
            self._scalar_calls += 1
            if self._scalar_calls == 1:
                return self.action
            return carton

    session = _LoadResultSession(task, line=_progress_line(task), action=action)

    async def get_command(*args, **kwargs):
        return SimpleNamespace(
            task_type="CARTON_LOAD_REQUEST",
            command_code=action.command_code,
            applied_result_id="load-result-2",
            result={"result": "SUCCESS"},
        )

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(get_command=get_command),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert carton.available_pcs == 12 - settled
    assert carton.state == "AT_WORK"
    assert task.upper_processed_qty == settled
    assert action.pending is (settled == 0)


@pytest.mark.asyncio
async def test_replayed_carton_load_result_does_not_decrement_again():
    task = _progress_task("OPEN-LOAD-IDEMPOTENT")
    task.upper_qty = 10
    carton = OpeningCarton(
        id="carton-row-idempotent",
        carton_id="WORK-IDEMPOTENT",
        task_id=task.task_id,
        product_code="548",
        cover_type="UPPER",
        barcode="BC-IDEMPOTENT",
        available_pcs=12,
        location="OP-WORK01",
        state="AT_WORK",
    )
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="CARTON_LOAD_REQUEST",
        state="SENT",
        carton_id=carton.carton_id,
        command_code="load-cmd-idempotent",
        sequence_no=1,
        action_ref="OPEN-LOAD-IDEMPOTENT:CARTON_LOAD_REQUEST:WORK-IDEMPOTENT:5",
        device_code="OP-ARM02",
        request_data={"cover_type": "UPPER", "planned_qty": 5},
        pending=False,
    )
    line = _progress_line(task)
    line.device_bindings["ARM02"] = "OP-ARM02"

    class _ReplaySession(_CartonProgressSession):
        def __init__(self):
            super().__init__(task, line, first_carton=carton)
            self.action = action

        async def scalar(self, query):
            self._scalar_calls += 1
            if "max(" in str(query):
                return 2
            if self._scalar_calls == 1:
                return self.action
            if self._scalar_calls == 2:
                return carton
            return None

    sessions = []

    def session_factory():
        session = _ReplaySession()
        sessions.append(session)
        return session

    async def get_command(*args, **kwargs):
        return SimpleNamespace(
            task_type="CARTON_LOAD_REQUEST",
            command_code=action.command_code,
            applied_result_id="load-result-idempotent",
            result={"result": "SUCCESS"},
        )

    async def create(session, **kwargs):
        return SimpleNamespace(command_code="next-load")

    service = _service(
        SimpleNamespace(
            session_factory=session_factory,
            ecs=SimpleNamespace(get_command=get_command, create=create),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert carton.available_pcs == 7
    assert task.upper_processed_qty == 5
    assert action.pending is False

    # The replayed action is ignored and a new load action is scheduled for the
    # remaining quantity. The old five pieces are never deducted again.
    assert await service.scan_pending() == 1
    assert carton.available_pcs == 7
    assert task.upper_processed_qty == 5
    assert len(sessions[-1].added) == 1
    assert sessions[-1].added[0].sequence_no == 2


@pytest.mark.asyncio
async def test_move_backward_result_waits_for_carton_arrived():
    task = _progress_task("OPEN-MOVE-001")
    line = _progress_line(task)
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="MOVE_BACKWARD",
        state="SENT",
        carton_id="CACHED-002",
        command_code="move-cmd-2",
        sequence_no=0,
        action_ref="OPEN-MOVE-001:MOVE_BACKWARD:CACHED-002",
        device_code="OP-BUFFER01",
        pending=True,
    )
    session = _Session(task, line=line, action=action)
    created = []

    async def create(session, **kwargs):
        created.append(kwargs)
        return SimpleNamespace(command_code="unexpected")

    async def get_command(*args, **kwargs):
        return SimpleNamespace(
            command_code="move-cmd-2",
            applied_result_id="move-result-2",
            result={"result": "SUCCESS"},
        )

    service = _service(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create, get_command=get_command),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert created == []
    assert task.pending is True
    assert action.state == "APPLIED"


@pytest.mark.asyncio
async def test_failed_pick_notifies_without_stopping_the_task():
    task = SimpleNamespace(
        task_id="OPEN-FAILED",
        workline_code="OPEN-LINE-01",
        state="STARTED",
        pending=True,
        upper_carton_id=None,
        lower_carton_id=None,
    )
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="PICK_AND_PUT",
        state="SENT",
        action_ref="OPEN-FAILED:PICK",
        command_code="cmd-1",
        sequence_no=1,
        carton_id=None,
        device_code="OP-ARM01",
    )
    created = {}

    async def create(session, **kwargs):
        created.update(kwargs)
        return SimpleNamespace(command_code="notify-1")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: _Session(task, action=action),
            ecs=SimpleNamespace(
                get_command=lambda *args, **kwargs: _async_value(
                    SimpleNamespace(result={"result": "FAILED"}, command_code="cmd-1")
                ),
                create=create,
            ),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert action.state == "FAILED"
    assert task.pending is True
    assert created["timeout_ms"] == 0
    assert created["command"].exception_code == "PICK_AND_PUT_FAILED"


@pytest.mark.asyncio
async def test_failed_pick_continues_when_notification_cannot_be_sent():
    task = SimpleNamespace(
        task_id="OPEN-NOTIFY-FAILED",
        workline_code="OPEN-LINE-01",
        state="STARTED",
        pending=True,
        upper_carton_id=None,
        lower_carton_id=None,
    )
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="PICK_AND_PUT",
        state="SENT",
        action_ref="OPEN-NOTIFY-FAILED:PICK",
        command_code="cmd-1",
        sequence_no=1,
        carton_id=None,
        device_code="OP-ARM01",
    )

    async def create(session, **kwargs):
        raise RuntimeError("notification unavailable")

    service = _service(
        SimpleNamespace(
            session_factory=lambda: _Session(task, action=action),
            ecs=SimpleNamespace(
                get_command=lambda *args, **kwargs: _async_value(
                    SimpleNamespace(result={"result": "FAILED"}, command_code="cmd-1")
                ),
                create=create,
            ),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert action.state == "FAILED"
    assert task.pending is True


@pytest.mark.asyncio
async def test_scan_pending_waits_for_scan_after_successful_pick_result_without_duplicate_action():
    task = SimpleNamespace(
        task_id="OPEN-004",
        workline_code="OPEN-LINE-01",
        state="STARTED",
        pending=True,
        upper_carton_id=None,
        lower_carton_id=None,
    )
    action = SimpleNamespace(
        task_id=task.task_id,
        kind="PICK_AND_PUT",
        state="APPLIED",
        command_code="cmd-1",
        sequence_no=1,
        request_data={"cover_type": "UPPER"},
        carton_id=None,
    )

    created = False

    async def create(*args, **kwargs):
        nonlocal created
        created = True

    service = _service(
        SimpleNamespace(
            session_factory=lambda: _Session(task, action=action),
            ecs=SimpleNamespace(
                get_command=lambda *args, **kwargs: _async_value(
                    SimpleNamespace(result={"result": "SUCCESS"})
                ),
                create=create,
            ),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert task.pending is True
    assert created is False


async def _async_value(value):
    return value
