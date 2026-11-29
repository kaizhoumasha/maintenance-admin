from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.businesses.opening_machine.ecs_event.scan_completed import (
    ScanCompletedData,
    scan_completed,
)
from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
from app.businesses.opening_machine.service import OpeningMachineService


class _Session:
    def __init__(self, task):
        self.task = task

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self

    async def scalars(self, query):
        return SimpleNamespace(all=lambda: [self.task])


class _StartedSession:
    def __init__(self, task, cartons, line):
        self.task = task
        self.cartons = cartons
        self.line = line
        self.added = []
        self._scalars_calls = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def begin(self):
        return self

    async def scalars(self, query):
        self._scalars_calls += 1
        values = [self.task] if self._scalars_calls == 1 else self.cartons
        return SimpleNamespace(all=lambda: values)

    async def scalar(self, query):
        return self.line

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
    service = OpeningMachineService(
        SimpleNamespace(session_factory=lambda: _Session(task), wms=wms), TaskStarted
    )

    assert await service.scan_pending() == 1
    assert task.state == "STARTING"
    assert task.execution_target_sets == 6
    assert task.pending is True
    assert task.started_message_id == 42
    assert sent["payload"].task_id == "OPEN-001"
    assert sent["payload"].execution_target_sets == 6


def test_opening_machine_reads_all_declared_position_bindings():
    line = SimpleNamespace(
        position_bindings={
            "UPPER_SOURCE": "STATION_A",
            "LOWER_SOURCE": "STATION_B",
            "CARTON_INLET": "STATION_INPUT01",
            "CARTON_SCAN": "STATION_SCAN1",
            "PICKING_STATION": "STATION_CCD",
            "REMAINING_BUFFER": "STATION_REMAININGBUFFER1",
            "NG_BUFFER": "STATION_NGBUFFER1",
            "OUTPUT_STATION": "STATION_OUTPUT01",
        }
    )

    assert OpeningMachineService._positions(line) == line.position_bindings
    assert OpeningMachineService._positions(SimpleNamespace(position_bindings={})) is None


@pytest.mark.asyncio
async def test_scan_pending_reads_positions_into_pick_and_put_intent():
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
        upper_carton_id=None,
        lower_carton_id=None,
    )
    upper = SimpleNamespace(
        carton_id="U001", cover_type="UPPER", product_code="548", state="AVAILABLE", available_pcs=4
    )
    lower = SimpleNamespace(
        carton_id="L001", cover_type="LOWER", product_code="548", state="AVAILABLE", available_pcs=4
    )
    line = SimpleNamespace(
        device_bindings={"ARM01": "OP-ARM01"},
        position_bindings={
            "UPPER_SOURCE": "STATION_A",
            "LOWER_SOURCE": "STATION_B",
            "CARTON_INLET": "STATION_INPUT01",
            "CARTON_SCAN": "STATION_SCAN1",
            "PICKING_STATION": "STATION_CCD",
            "REMAINING_BUFFER": "STATION_REMAININGBUFFER1",
            "NG_BUFFER": "STATION_NGBUFFER1",
            "OUTPUT_STATION": "STATION_OUTPUT01",
        },
    )
    session = _StartedSession(task, [upper, lower], line)
    sent = {}

    async def create(session, **kwargs):
        sent.update(kwargs)
        return SimpleNamespace(command_code="cmd-1")

    service = OpeningMachineService(
        SimpleNamespace(
            session_factory=lambda: session,
            ecs=SimpleNamespace(create=create),
            wms=SimpleNamespace(),
        ),
        TaskStarted,
    )

    assert await service.scan_pending() == 1
    assert sent["device_code"] == "OP-ARM01"
    assert sent["command"].source.location_id == "STATION_A"
    assert sent["command"].target.location_id == "STATION_INPUT01"
    assert "carton_id" not in sent["command"].model_dump()


@pytest.mark.asyncio
async def test_scan_completed_fills_carton_id_after_pick_and_put():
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

    class Session:
        def __init__(self):
            self.calls = 0

        async def scalar(self, query):
            self.calls += 1
            return action if self.calls == 1 else task

    notes = []
    ctx = SimpleNamespace(
        session=Session(),
        device_code="OP-ARM01",
        note=lambda *args, **kwargs: notes.append(args),
    )
    await scan_completed(
        ctx,
        ScanCompletedData(location="STATION_SCAN1", barcode="U001", source_command_code="cmd-1"),
    )

    assert action.carton_id == "U001"
    assert task.upper_carton_id == "U001"
    assert notes == []


@pytest.mark.asyncio
async def test_scan_completed_ignores_terminal_action_from_wrong_device():
    action = SimpleNamespace(
        id="action-1",
        task_id="OPEN-002",
        kind="PICK_AND_PUT",
        state="FAILED",
        carton_id=None,
        command_code="cmd-1",
        device_code="OP-ARM01",
        request_data={"cover_type": "UPPER"},
    )
    notes = []

    class Session:
        async def scalar(self, query):
            return action

    ctx = SimpleNamespace(
        session=Session(),
        device_code="OP-ARM02",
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
    )
    line = SimpleNamespace(
        device_bindings={"ARM01": "OP-ARM01"},
        position_bindings={
            "UPPER_SOURCE": "STATION_A",
            "LOWER_SOURCE": "STATION_B",
            "CARTON_INLET": "STATION_INPUT01",
            "CARTON_SCAN": "STATION_SCAN1",
            "PICKING_STATION": "STATION_CCD",
            "REMAINING_BUFFER": "STATION_REMAININGBUFFER1",
            "NG_BUFFER": "STATION_NGBUFFER1",
            "OUTPUT_STATION": "STATION_OUTPUT01",
        },
    )

    class Session:
        def __init__(self):
            self.scalar_calls = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def begin(self):
            return self

        async def scalars(self, query):
            return SimpleNamespace(all=lambda: [task])

        async def scalar(self, query):
            self.scalar_calls += 1
            return action if self.scalar_calls == 1 else line

    session = Session()
    command = SimpleNamespace(result=None)
    service = OpeningMachineService(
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


@pytest.mark.asyncio
async def test_scan_pending_waits_for_scan_after_successful_pick_result_without_duplicate_action():
    task = SimpleNamespace(
        task_id="OPEN-004",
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
        carton_id=None,
    )

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def begin(self):
            return self

        async def scalars(self, query):
            return SimpleNamespace(all=lambda: [task])

        async def scalar(self, query):
            return action

    created = False

    async def create(*args, **kwargs):
        nonlocal created
        created = True

    service = OpeningMachineService(
        SimpleNamespace(
            session_factory=lambda: Session(),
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
