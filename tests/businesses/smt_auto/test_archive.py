"""Original task ownership and the inbound retention boundary through the shared receiver."""

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.businesses._components.rack_dispatch.service import RackDispatch
from app.businesses.smt_auto.archive import RETENTION_MS, Archive
from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoTask,
    AutoTaskInput,
    AutoTaskRequest,
)
from app.businesses.smt_auto.rack_ports import AutoRackPorts


async def test_cancelled_inbound_archive_keeps_original_owner_and_stable_refusal(auto_receiver):
    host = auto_receiver
    issued = host.message(
        "issued",
        dict(
            task_id="archive",
            task_type="AUTO",
            business_type="inbound",
            workline_code="AUTO-TEST",
            queue_revision=1,
            dispatch_sequence=1,
        ),
    )
    assert (await host.deliver(issued)).status_code == 202
    cancel = host.message("cancel", dict(task_id="archive", cancel_scope="TASK"))
    cancel["timestamp"] = 1
    assert (await host.deliver(cancel)).status_code == 202
    archive = Archive(None, AutoRackPorts(RackDispatch("smt_auto", host.transactions.capabilities)))
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "archive")
        closed = task.closed_at_ms
        assert closed > cancel["timestamp"]
        assert not await archive.clean(
            session,
            archive_ticket="backup-verified",
            task_id=task.task_id,
            now_ms=cancel["timestamp"] + RETENTION_MS,
        )
        assert not await archive.clean(
            session,
            archive_ticket="backup-verified",
            task_id=task.task_id,
            now_ms=closed + RETENTION_MS - 1,
        )
    assert (await host.deliver(issued)).status_code == 200
    async with host.factory.begin() as session:
        assert not await archive.clean(session, task_id="archive", now_ms=closed + RETENTION_MS)
        assert not await archive.clean(
            session, task_id="archive", now_ms=closed + RETENTION_MS, archive_ticket="  "
        )
        assert await session.scalar(select(func.count()).select_from(AutoTaskInput)) > 0
        assert await archive.clean(
            session,
            archive_ticket="backup-verified",
            task_id="archive",
            now_ms=closed + RETENTION_MS,
        )
        assert await session.scalar(select(func.count()).select_from(AutoTaskInput)) == 0
        task = await session.get(AutoTask, "archive")
        assert task.rack_retention_basis["archive_ticket"] == "backup-verified"
    first = await host.deliver(issued)
    second = await host.deliver(issued)
    assert first.status_code == 409 and first.body == second.body
    assert first.body["timestamp"] == closed + RETENTION_MS
    assert first.body["data"] == {"reason_code": "STATE_CONFLICT"}
    changed = {**issued, "data": {**issued["data"], "dispatch_sequence": 2}}
    assert (await host.deliver(changed)).body["data"] == {"reason_code": "IDEMPOTENCY_CONFLICT"}


@pytest.mark.parametrize("status", ["COMPLETED", "CANCELLED"])
async def test_archive_waits_for_last_material_evidence_and_retains_it_for_seven_days(
    auto_receiver, status
):
    host = auto_receiver
    rack_ports = AutoRackPorts(RackDispatch("smt_auto", host.transactions.capabilities))

    async def proven_completion(session, task, *, now_ms):
        # Isolate detail retention from the separately tested public result readers.
        return {"original_completion": task.task_id}

    async def released_bins(session, task):
        return list(
            await session.scalars(select(AutoBinWork).where(AutoBinWork.task_id == task.task_id))
        )

    async def original_result(session, **identity):
        return SimpleNamespace(
            **identity,
            availability="FOUND",
            response_state="VALID",
            http_status=200,
            response_code="DECIDED",
            response_data={"result": "COMPLETED"},
            response_timestamp=90,
        )

    archive = Archive(
        SimpleNamespace(
            retention_basis=proven_completion,
            _released_bins=released_bins,
            requests=SimpleNamespace(get_result=original_result),
        ),
        rack_ports,
    )
    async with host.factory.begin() as session:
        session.add(
            AutoTask(
                task_id="plate-task",
                business_type="inbound",
                work_line_id=host.line_id,
                workline_code="AUTO-TEST",
                issued_operation_id="issued",
                issued_timestamp=1,
                issued_data={},
                dispatch_sequence=1,
                status=status,
                plan_revision=1,
                pending=False,
                closed_at_ms=100,
                direct_obligations_closed_at_ms=100,
            )
        )
        await session.flush()
        work = AutoBinWork(
            task_id="plate-task",
            business_type="inbound",
            work_line_id=host.line_id,
            arrival_id="arrival",
            device_code="scan",
            raw_bin_code="bin",
            bin_code="bin",
            scanned_at=1,
            association="TASK",
            status="COMPLETED",
            release_command_code="release",
            release_consumed_at_ms=90,
            release_result_ref="released",
            pending=False,
        )
        session.add(work)
        await session.flush()
        initial = AutoInboundDecisionRound(
            task_id="plate-task",
            purpose="WORK_PLAN",
            bin_work_id=work.id,
            stage_key="first",
            round_no=1,
            operation="putaway.work_plan@v1",
            operation_id="plan",
            message_id=1,
            consumed_at_ms=10,
            response_snapshot={"data": {"result": "READY"}},
            request_data={},
            unresolved=False,
        )
        session.add(initial)
        await session.flush()
        plate = AutoInboundPlate(
            task_id="plate-task",
            bin_work_id=work.id,
            grant_kind="WORK_PLAN",
            grant_operation_id=initial.operation_id,
            work_line_id=host.line_id,
            workline_code="AUTO-TEST",
            task_type="AUTO",
            plan_revision=1,
            grant_round_id=initial.id,
            grant_snapshot={},
            source_locator={"rack_id": "rack", "bin_code": "bin", "cell_id": "cell"},
            source_params={},
            source_arrival_snapshot={},
            pick_call_key="pick",
            business_status="CANCELLED",
            parent_cancelled_at_ms=90,
            parent_cancel_basis={"kind": "FORCE_CLOSE"},
            direct_obligations_closed_at_ms=100,
            pending=False,
        )
        session.add(plate)
        await session.flush()
        decision = AutoInboundDecisionRound(
            task_id="plate-task",
            purpose="MATERIAL_DECIDE",
            plate_id=plate.id,
            stage_key="decision",
            round_no=1,
            operation="putaway.material.decide@v1",
            operation_id="decision",
            message_id=2,
            request_data={},
            unresolved=True,
        )
        session.add(decision)
        await session.flush()
        plate.current_decision_round_id = decision.id
        completion = AutoTaskRequest(
            task_id="plate-task",
            purpose="COMPLETION",
            operation="sorting.task.completion_confirm@v1",
            operation_id="close",
            requested_plan_revision=1,
            message_id=3,
            request_data={"task_id": "plate-task", "last_applied_plan_revision": 1},
            completion_result={"result": "COMPLETED"},
            response_snapshot={
                "http_status": 200,
                "code": "DECIDED",
                "data": {"result": "COMPLETED"},
                "timestamp": 90,
            },
            consumed_at_ms=100,
            unresolved=False,
        )
        session.add(completion)
    args = dict(task_id="plate-task", archive_ticket="backup-verified")
    async with host.factory.begin() as session:
        assert not await archive.clean(session, **args, now_ms=200 + RETENTION_MS)
        decision = await session.get(AutoInboundDecisionRound, decision.id)
        decision.unresolved = False
        decision.consumed_at_ms = 200
        decision.response_snapshot = {"data": {"result": "WAIT"}}
        plate = await session.get(AutoInboundPlate, plate.id)
        plate.report_message_id = 4
        plate.report_state = "PENDING"
        await session.flush()
        assert not await archive.clean(session, **args, now_ms=300 + RETENTION_MS)
        plate.report_state = "RECORDED"
        plate.report_consumed_at_ms = 300
        plate.direct_obligations_closed_at_ms = 300
        plate.pick_command_code = "original-pick"
        plate.pick_state = "UNKNOWN"
        await session.flush()
        assert not await archive.clean(session, **args, now_ms=400 + RETENTION_MS)
        plate.pick_consumed_at_ms = 400
        plate.pick_state = "SUCCEEDED"
        plate.pick_result_ref = "original-pick-result"
        await session.flush()
        assert not await archive.clean(session, **args, now_ms=400 + RETENTION_MS - 1)
        if status == "CANCELLED":
            completion = await session.get(AutoTaskRequest, completion.id)
            saved = completion.response_snapshot
            completion.response_snapshot = {**saved, "timestamp": 91}
            await session.flush()
            assert not await archive.clean(session, **args, now_ms=400 + RETENTION_MS)
            completion.response_snapshot = saved
            await session.flush()
        assert await archive.clean(session, **args, now_ms=400 + RETENTION_MS)
        for model in (AutoInboundPlate, AutoInboundDecisionRound, AutoBinWork):
            assert await session.scalar(select(func.count()).select_from(model)) == 0
        assert (await session.get(AutoTask, "plate-task")).details_cleaned


async def test_cancelled_archive_waits_for_late_original_prepare_recovery(auto_receiver):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = auto_receiver
    issued = host.message(
        "issued",
        dict(
            task_id="late-prepare",
            task_type="AUTO",
            business_type="inbound",
            workline_code="AUTO-TEST",
            queue_revision=1,
            dispatch_sequence=1,
        ),
    )
    assert (await host.deliver(issued)).status_code == 202
    assert (
        await host.transactions.advance("PREPARE_NEXT", host.line_id, now_ms=100) == "late-prepare"
    )
    cancel = host.message("cancel", dict(task_id="late-prepare", cancel_scope="TASK"))
    assert (await host.deliver(cancel)).status_code == 202
    dispatch = RackDispatch("smt_auto", host.transactions.capabilities)
    archive = Archive(
        TaskFlow(host.transactions.host.wms, dispatch=dispatch), AutoRackPorts(dispatch)
    )
    async with host.factory.begin() as session:
        task = await session.get(AutoTask, "late-prepare")
        recovered_at = task.closed_at_ms + 10_000
        assert not await archive.clean(
            session,
            archive_ticket="backup-verified",
            task_id=task.task_id,
            now_ms=recovered_at + RETENTION_MS,
        )
    await host.accept_prepare()
    assert (
        await host.transactions.advance("PREPARE_RESULT", "late-prepare", now_ms=recovered_at)
        == "CANCELLED"
    )
    async with host.factory.begin() as session:
        assert not await archive.clean(
            session,
            archive_ticket="backup-verified",
            task_id="late-prepare",
            now_ms=recovered_at + RETENTION_MS - 1,
        )
        assert await archive.clean(
            session,
            archive_ticket="backup-verified",
            task_id="late-prepare",
            now_ms=recovered_at + RETENTION_MS,
        )
