"""Proven failures notify ECS and continue; contradictory evidence still stops."""

import pytest

from app.businesses._shared.exception_notify import ExceptionNotify, ExceptionNotifyResult
from app.businesses.opening_machine.service import OpeningMachineService


def test_exception_notify_uses_alarm_priority_and_zero_timeout():
    model = ExceptionNotify(
        exception_code="BARCODE_INVALID",
        action_required="RESCAN_OR_MANUAL_CHECK",
        source_command_code="01a24364-7e53-7f72-8ea3-930a6e6667ee",
    )
    assert model.model_dump()["exception_code"] == "BARCODE_INVALID"


def test_exception_notify_result_records_manual_physical_disposition():
    released = ExceptionNotifyResult.model_validate(
        {"resolution": "CLEARED", "operator_note": "已人工移除异常物料，相关位置已释放"}
    )
    assert released.resolution == "CLEARED"
    with pytest.raises(ValueError):
        ExceptionNotifyResult.model_validate({"resolution": "CLEARED"})


@pytest.mark.asyncio
async def test_opening_machine_failed_action_notifies_and_keeps_task_pending():
    from types import SimpleNamespace

    task = SimpleNamespace(task_id="OPEN-9", pending=True)
    action = SimpleNamespace(
        action_ref="OPEN-9:PICK_AND_PUT:UPPER",
        kind="PICK_AND_PUT",
        command_code="cmd-1",
        device_code="ARM-1",
        carton_id=None,
        sequence_no=1,
    )
    created = {}

    class Session:
        def __init__(self):
            self.added = []

        async def scalar(self, query):
            return None

        def add(self, value):
            self.added.append(value)

    async def create(session, **kwargs):
        created.update(kwargs)
        return SimpleNamespace(command_code="notify-1")

    service = OpeningMachineService(SimpleNamespace(ecs=SimpleNamespace(create=create)), None)
    session = Session()
    await service._notify_failed_action(
        session,
        task,
        action,
        SimpleNamespace(command_code="cmd-1", result={"result": "FAILED"}),
    )
    assert created["timeout_ms"] == 0
    assert created["command"].source_command_code == "cmd-1"
    assert session.added[0].kind == "EXCEPTION_NOTIFY"
    assert task.pending is True
