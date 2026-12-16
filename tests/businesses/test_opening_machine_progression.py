from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.businesses.opening_machine.ecs_event.scan_completed import (
    ScanCompletedData,
    scan_completed,
)
from app.businesses.opening_machine.request.opening_machine_task_started_v1 import TaskStarted
from app.businesses.opening_machine.service import OpeningMachineService


class _Session:
    def __init__(self, task, *, line=None, action=None):
        self.task = task
        self.line = line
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
            "PICKING_STATION": "STATION_CCD",
            "REMAINING_BUFFER": "STATION_REMAININGBUFFER1",
            "NG_BUFFER": "STATION_NGBUFFER1",
            "OUTPUT_STATION": "STATION_OUTPUT01",
        },
    )
    action = SimpleNamespace(state="SENT", command_code="upper", carton_id="U001")
    session = _Session(task, line=line, action=action if follow_up else None)
    sent = {}

    async def create(session, **kwargs):
        sent.update(kwargs)
        return SimpleNamespace(command_code="cmd-1")

    service = OpeningMachineService(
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
    if follow_up:
        assert sent["trigger_result"].command_code == "upper"
        assert sent["trigger_result"].applied_result_id == "upper-result"
    else:
        assert sent["trigger_result"] is None
    assert sent["command"].source.location_id == ("STATION_B" if follow_up else "STATION_A")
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

    session = SimpleNamespace(scalar=AsyncMock(side_effect=[action.task_id, task, action]))

    notes = []
    ctx = SimpleNamespace(
        session=session,
        device_code="OP-ARM02",
        binding=SimpleNamespace(device_bindings={"ARM01": "OP-ARM01"}),
        work_line_id=1,
        note=lambda *args, **kwargs: notes.append(args),
    )
    await scan_completed(
        ctx,
        ScanCompletedData(location="STATION_SCAN1", barcode="U001", source_command_code="cmd-1"),
    )

    assert action.carton_id == "U001"
    assert task.upper_carton_id == "U001"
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

    service = OpeningMachineService(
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

    service = OpeningMachineService(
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

    created = False

    async def create(*args, **kwargs):
        nonlocal created
        created = True

    service = OpeningMachineService(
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
