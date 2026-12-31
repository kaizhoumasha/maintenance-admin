"""Only proven external waits may suspend normal opening-machine scans."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.businesses.opening_machine.models import (
    OpeningAction,
    OpeningCarton,
    OpeningSupplyEntry,
    OpeningTask,
)
from app.businesses.opening_machine.service import OpeningMachineService
from app.integrations.ecs_command.contracts import CommandView


def order(key="active", **values):
    return OpeningTask(
        id=key,
        task_id=key,
        workline_code="line",
        product_code="P",
        task_version=1,
        requested_sets=1,
        execution_target_sets=1,
        dispatch_sequence=1,
        **values,
    )


def opening():
    return OpeningAction(
        id="open",
        task_id="active",
        carton_id="box",
        kind="OPEN_CARTON",
        sequence_no=1,
        action_ref="original",
        command_code="arm2",
        device_code="device",
        state="SENT",
        request_data=dict(cover_type="UPPER", planned_qty=1, source_command_code="arm1"),
    )


@pytest.fixture
def service(callback_db):
    async def read(session, *, owner, command_code, for_update=False):
        assert not for_update and owner.domain == "opening_machine"
        return commands.get(command_code)

    commands = {}
    caps = SimpleNamespace(
        session_factory=callback_db,
        ecs=SimpleNamespace(get_command=read),
        wms=SimpleNamespace(get_result=AsyncMock()),
    )
    return OpeningMachineService(caps, None), commands


def command(done):
    return CommandView(
        "arm2",
        "SUCCEEDED" if done else "WAITING_RESULT",
        "DONE",
        True,
        {"result": "SUCCESS"} if done else None,
        None,
        False,
        task_type="OPEN_CARTON",
        device_code="device",
        applied_result_id="r" if done else None,
    )


async def test_opening_wait_for_acknowledged_command_resumes_on_result(callback_db, service):
    host, commands = service
    async with callback_db.begin() as session:
        session.add_all([order(state="STARTED"), opening()])
    assert not await host.periodic_terminal()
    commands["arm2"] = command(False)
    assert await host.periodic_terminal()
    commands["arm2"] = command(True)
    assert not await host.periodic_terminal()


@pytest.mark.parametrize("pending", [True, False])
async def test_settled_opening_waits_only_until_arrival_evidence(callback_db, service, pending):
    host, commands = service
    commands["arm2"] = command(True)
    async with callback_db.begin() as session:
        task = order(
            state="STARTED",
            upper_processed_qty=1,
            lower_processed_qty=1,
            wait_reason="ACTION_RESULT_CONFLICT",
        )
        action = opening()
        action.state, action.pending = "APPLIED", pending
        action.request_data = dict(action.request_data, settled=True, settled_qty=1)
        session.add_all(
            [
                task,
                action,
                OpeningCarton(
                    id="box",
                    carton_id="box",
                    task_id="active",
                    product_code="P",
                    cover_type="UPPER",
                    barcode="box",
                    source_command_code="arm1",
                    available_pcs=0,
                    location="OP-WORK01",
                    state="RESERVED",
                ),
            ]
        )
    # A settled quantity alone cannot prove that the original outbound fact was recorded.
    assert not await host.periodic_terminal()
    async with callback_db.begin() as session:
        original = await session.get(OpeningAction, "open")
        original.request_data = dict(
            original.request_data, outbound={"result_id": "other", "outbound_qty": 1}
        )
    assert not await host.periodic_terminal()
    async with callback_db.begin() as session:
        original = await session.get(OpeningAction, "open")
        original.request_data = dict(
            original.request_data, outbound={"result_id": "r", "outbound_qty": 1}
        )
    assert await host.periodic_terminal()
    async with callback_db.begin() as session:
        original = await session.get(OpeningAction, "open")
        assert original.pending is pending and original.command_code == "arm2"
        assert (await session.get(OpeningTask, "active")).pending
        original.request_data = dict(original.request_data, work_arrived=True)
    assert not await host.periodic_terminal()


async def test_reported_order_retains_line_but_other_line_still_polls_status(callback_db, service):
    host, _ = service
    host.capabilities.wms.get_result.return_value = SimpleNamespace(
        availability="FOUND",
        operation="opening_machine.task.supply_report@v1",
        message_id=10,
        operation_id="report",
        delivery_status="DONE",
        response_code="RECORDED",
    )
    async with callback_db.begin() as session:
        session.add_all(
            [
                order(
                    state="STARTED",
                    pending=False,
                    supply_report_operation_id="report",
                    supply_report_message_id=10,
                    upper_processed_qty=1,
                    lower_processed_qty=1,
                ),
                OpeningSupplyEntry(
                    id="entry",
                    task_id="active",
                    product_code="P",
                    cover_type="UPPER",
                    sequence_no=1,
                    drawn_pcs=1,
                    success_pcs=1,
                    ng_pcs=0,
                    payload={},
                    pending=False,
                ),
                order("queued", state="QUEUED"),
            ]
        )
    assert await host.periodic_terminal()
    async with callback_db.begin() as session:
        (await session.get(OpeningTask, "queued")).workline_code = "other"
    assert not await host.periodic_terminal()
