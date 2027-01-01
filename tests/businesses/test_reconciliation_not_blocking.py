from types import SimpleNamespace

import pytest


def _result(code, device, *, status="SUCCESS", actual_qty=1):
    return {
        "command_code": code,
        "device_code": device,
        "result": status,
        "finish_time": 1,
        "data": {"actual_qty": actual_qty, "pick_and_put_result": "PUT_FINISHED"},
    }


@pytest.mark.asyncio
async def test_smt_auto_inbound_accepts_applied_result_with_reconciliation():
    from app.businesses.smt_auto.inbound import Inbound
    from app.integrations.ecs_command.contracts import ResultEnvelope

    code = "put-code"
    plate = SimpleNamespace(
        put_command_code=code,
        put_call_key="put-key",
        target_snapshot={"put_command": {"device_code": "ARM01"}},
        source_arrival_snapshot={},
        barcode=None,
        scanned_at_ms=None,
    )
    view = SimpleNamespace(
        command_code=code,
        status="SUCCEEDED",
        device_code="ARM01",
        task_type="PICK_AND_PUT",
        hold_reason=None,
        needs_reconciliation=True,
        result=_result(code, "ARM01"),
    )

    class Ecs:
        async def get_by_call(self, session, *, owner, call_key):
            return view

    inbound = Inbound.__new__(Inbound)
    inbound.ecs = Ecs()
    result = await inbound._result(None, plate, "put")
    assert isinstance(result, ResultEnvelope)


def test_bin_roller_applied_result_ignores_reconciliation_flag():
    from app.businesses._components.bin_roller.scan_flow import applied_result

    code = "move-code"
    view = SimpleNamespace(
        command_code=code,
        status="SUCCEEDED",
        hold_reason=None,
        needs_reconciliation=True,
        result=_result(code, "CTU01"),
    )
    result = applied_result(view, code, "CTU01")
    assert result.command_code == code


@pytest.mark.parametrize(
    "reconcile,hold,accepted", [(True, None, False), (False, "HELD", False), (False, None, True)]
)
def test_scan2_release_success_requires_clear_result(reconcile, hold, accepted):
    from app.businesses.smt_auto.task_flow import TaskFlow

    code = "release-code"
    work = SimpleNamespace(release_command_code=code, device_code="CTU01")
    view = SimpleNamespace(
        command_code=code,
        task_type="MOVE_FORWARD",
        device_code="CTU01",
        status="SUCCEEDED",
        hold_reason=hold,
        needs_reconciliation=reconcile,
        result=_result(code, "CTU01"),
    )
    assert (TaskFlow._release_success(work, view) is not None) is accepted


def test_coarse_sorting_put_outcome_ignores_reconciliation_flag():
    from app.businesses.coarse_sorting.service import CoarseSortingService

    service = CoarseSortingService.__new__(CoarseSortingService)
    code = "put-code"
    command = SimpleNamespace(
        command_code=code,
        status="SUCCEEDED",
        needs_reconciliation=True,
        result={
            **_result(code, "ARM01"),
            "data": {"actual_qty": 1, "location": "BIN-A"},
        },
    )
    put = {
        "kind": "PUT_TO_BIN",
        "command_owner": "coarse_sorting",
        "call_key": "put-key",
        "command_code": code,
        "device_code": "ARM01",
        "resource_snapshot": {
            "device_code": "ARM01",
            "role": "OUTPUT_ARM",
            "completion_location": "BIN-A",
        },
    }
    assert service._put_outcome_matches(put, command)


def test_xray_command_evidence_ignores_reconciliation_flag():
    from app.businesses.xray.evidence import command_evidence

    view = SimpleNamespace(
        needs_reconciliation=True,
        result={"data": {"reel_id": "reel-1"}},
    )
    reel = SimpleNamespace(reel_id="reel-1")
    assert command_evidence(reel, ["PICK"], {"PICK": view}) is None
