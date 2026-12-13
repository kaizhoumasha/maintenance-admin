from datetime import UTC, datetime
from uuid import uuid4

from app.businesses._components.bin_roller.models import BinReturn
from app.businesses.smt_auto.models import (
    AutoBinWork,
    AutoInboundDecisionRound,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoTask,
)
from app.businesses.smt_auto.snapshot import read_snapshot
from app.core.identifiers import uuid7
from app.models import EcsCommand, EcsResultEvidence, WmsHttpExchange, WorkLine
from app.schemas.smt_auto_snapshot import SmtAutoSnapshotFields


def _task(name, line, direction, status):
    return AutoTask(
        task_id=name,
        business_type=direction,
        work_line_id=line.id,
        workline_code=line.line_code,
        issued_operation_id=name,
        issued_timestamp=1,
        issued_data={},
        dispatch_sequence=1,
        status=status,
    )


def _bin(task, *, pending=True):
    return AutoBinWork(
        work_line_id=task.work_line_id,
        task_id=task.task_id,
        business_type=task.business_type,
        arrival_id=task.task_id,
        device_code="scan",
        raw_bin_code="shared-code",
        bin_code="shared-code",
        scanned_at=100,
        association="TASK",
        pending=pending,
    )


def _command(code, *, result_received=False, applied=False, result="SUCCESS"):
    at = datetime.now(UTC)
    command = EcsCommand(
        id=uuid4(),
        command_code=code,
        owner_domain="smt_auto",
        call_key=code,
        call_key_digest=code,
        input_raw=b"{}",
        request_wire=b"{}",
        request_sha256="digest",
        device_code="arm",
        task_type="PICK_AND_PUT",
        route={},
        target="ecs",
        delivery_snapshot={},
        expires_at=at,
        created_at=at,
        status={"SUCCESS": "SUCCEEDED", "FAILED": "FAILED"}[result]
        if applied
        else "WAITING_RESULT",
        delivery_status="DONE",
        blocked=False,
        needs_reconciliation=False,
        ack_record_id=uuid4(),
        applied_result_id=f"{code}-result" if applied else None,
    )
    if not result_received:
        return [command]
    return [
        command,
        EcsResultEvidence(
            command_code=code,
            semantic_digest=f"{code}-result",
            effective_payload={"result": result},
            applied=applied,
            http_status=200 if applied else 409,
            response_wire=b"{}",
            response_sha256="digest",
            occurred_at=at,
        ),
    ]


async def test_auto_snapshot_keeps_previous_work_and_distinguishes_parallel_plate_evidence(db):
    line = WorkLine(line_code="AUTO", line_name="自动线", business_code="smt_auto")
    other_line = WorkLine(line_code="OTHER", line_name="其他自动线", business_code="smt_auto")
    db.add_all((line, other_line))
    await db.flush()
    active = _task("current", line, "outbound", "EXECUTING")
    previous = _task("previous", line, "inbound", "CANCELLED")
    settled = _task("settled", line, "outbound", "COMPLETED")
    cancelled_without_work = _task("cancelled-without-work", line, "outbound", "CANCELLED")
    cancelled_without_work.closed_at_ms = 300
    other = _task("other", other_line, "inbound", "EXECUTING")
    db.add_all((active, previous, settled, cancelled_without_work, other))
    await db.flush()
    active_bin, previous_bin = _bin(active), _bin(previous)
    db.add_all((active_bin, previous_bin, _bin(settled, pending=False), _bin(other)))
    await db.flush()

    for number, time in ((1, 120), (2, 170)):
        db.add(
            AutoInboundDecisionRound(
                task_id=previous.task_id,
                purpose="WORK_PLAN",
                bin_work_id=previous_bin.id,
                stage_key="initial",
                round_no=number,
                operation="putaway.work_plan@v1",
                operation_id=f"wait-{number}",
                message_id=10 + number,
                request_data={"internal": "should not appear"},
                response_snapshot={"data": {"result": "WAIT", "internal": "should not appear"}},
                response_recorded_at_ms=time,
                consumed_at_ms=time,
                wait_recorded_at_ms=time,
                next_eligible_at_ms=time + 50,
                unresolved=False,
            )
        )

    for number, state in enumerate(("ACK", "RESULT", "APPLIED", "CONSUMED"), start=1):
        grant = AutoOutboundDecisionRound(
            task_id=active.task_id,
            purpose="WORK_PLAN",
            bin_work_id=active_bin.id,
            stage_key="plan",
            round_no=number,
            operation="outbound.bin.work_plan@v1",
            operation_id=f"plan-{number}",
            message_id=number,
            request_data={},
            unresolved=False,
        )
        db.add(grant)
        await db.flush()
        db.add_all(_command(state, result_received=number > 1, applied=number > 2))
        db.add(
            AutoOutboundPlate(
                task_id=active.task_id,
                bin_work_id=active_bin.id,
                grant_kind="READY",
                grant_round_id=grant.id,
                grant_snapshot={},
                source_locator={
                    "type": "BIN_CELL",
                    "bin_code": "shared-code",
                    "cell_id": str(number),
                },
                source_params={},
                source_arrival_snapshot={},
                target_snapshot={
                    "type": "RACK_SLOT",
                    "rack_id": "target-rack",
                    "rack_face": "B",
                    "slot_id": "B1",
                    "rack_layer": 1,
                    "rack_column": 2,
                },
                pick_call_key=state,
                pick_command_code=state,
                pick_consumed_at_ms=180 if state == "CONSUMED" else None,
            )
        )
    await db.flush()

    state = await read_snapshot(db, line, {"positions", "work"})
    snapshot = SmtAutoSnapshotFields.model_validate(state)
    assert snapshot.work is not None
    assert len(snapshot.work.groups) == 3
    groups = {group.task_id: group for group in snapshot.work.groups}
    assert groups["settled"].task_status == "COMPLETED"
    assert not groups["settled"].pending
    assert groups["previous"].task_status == "CANCELLED"
    assert groups["previous"].pending
    wait = groups["previous"].work_plan
    assert wait is not None
    assert (wait.operation_id, wait.wait_count) == ("wait-2", 2)
    assert (wait.first_wait_at_ms, wait.last_wait_at_ms, wait.next_eligible_at_ms) == (
        120,
        170,
        220,
    )
    assert "should not appear" not in snapshot.model_dump_json()

    plates = {plate.pick.command_code: plate for plate in groups["current"].plates}
    assert len(plates) == 4
    assert plates["ACK"].waiting_for == "ECS_RESULT"
    assert plates["ACK"].pick.ack_recorded and not plates["ACK"].pick.result_received
    assert plates["RESULT"].waiting_for == "WES_REVIEW_RESULT"
    assert plates["RESULT"].pick.result_received and plates["RESULT"].pick.applied_result_id is None
    assert plates["APPLIED"].waiting_for == "WES_APPLY_RESULT"
    assert plates["APPLIED"].pick.applied_result_id == "APPLIED-result"
    assert plates["APPLIED"].pick.consumed_at_ms is None
    assert plates["CONSUMED"].stage == "PICK_APPLIED"
    assert plates["CONSUMED"].pick.consumed_at_ms == 180
    assert plates["ACK"].grant.operation_id == "plan-1"
    assert plates["CONSUMED"].source.cell_id == "4"
    target = plates["CONSUMED"].target
    assert (target.rack_face, target.slot_id, target.rack_layer, target.rack_column) == (
        "B",
        "B1",
        1,
        2,
    )

    partial = await read_snapshot(db, line, {"positions"})
    assert partial["work"] is None
    assert partial["snapshot_revision"] == {"positions": state["snapshot_revision"]["positions"]}


async def test_auto_snapshot_requires_original_reply_identity_and_keeps_open_previous_return(db):
    line = WorkLine(line_code="AUTO", line_name="自动线", business_code="smt_auto")
    db.add(line)
    await db.flush()
    task = _task("work", line, "inbound", "EXECUTING")
    db.add(task)
    await db.flush()
    subject = _bin(task)
    db.add(subject)
    await db.flush()

    operation, operation_id = "putaway.work_plan@v1", uuid7()
    db.add_all(
        (
            AutoInboundDecisionRound(
                task_id=task.task_id,
                purpose="WORK_PLAN",
                bin_work_id=subject.id,
                stage_key="initial",
                round_no=1,
                operation=operation,
                operation_id=str(operation_id),
                message_id=24,
                request_data={},
            ),
            BinReturn(
                id="original-return",
                owner_domain="smt_auto",
                work_line_id=line.id,
                scope_id="previous-line-visit",
                bin_code="return-bin",
                scan3_event_id=31,
                scan3_visit_key=str(31),
                is_current=False,
                return_state="WAITING",
            ),
        )
    )
    now = datetime(2026, 12, 13, tzinfo=UTC)
    details = dict(
        initiator="WES",
        traffic_source="PEER",
        interaction_kind="DECISION",
        started_at=now,
        finished_at=now,
        response_observed_at=now,
        http_method="POST",
        endpoint_path="/decisions",
        request_wire_state="UNAVAILABLE",
        response_wire_state="UNAVAILABLE",
        attempt_state="RESPONSE_OBSERVED",
        protocol_verdict="DELIVERED",
        message_id=24,
    )
    db.add(
        WmsHttpExchange(
            id=uuid7(),
            operation=operation,
            operation_id=uuid7(),
            lease_id="other-attempt",
            **details,
        )
    )
    await db.flush()
    state = await read_snapshot(db, line, {"work"})
    work = SmtAutoSnapshotFields.model_validate(state).work
    assert work.groups[0].waiting_for == "WMS_DECISION"
    assert work.groups[0].work_plan.exchange_id is None
    assert work.returns[0].id == "original-return"
    assert not work.returns[0].is_current

    exchange_id = uuid7()
    db.add(
        WmsHttpExchange(
            id=exchange_id,
            operation=operation,
            operation_id=operation_id,
            lease_id="exact-attempt",
            **details,
        )
    )
    await db.flush()
    latest = await read_snapshot(db, line, {"work"})
    group = SmtAutoSnapshotFields.model_validate(latest).work.groups[0]
    assert group.waiting_for == "WES_APPLY_DECISION"
    assert group.work_plan.exchange_id == str(exchange_id)
    assert group.work_plan.response_observed_at_ms == 1_797_120_000_000
    assert group.work_plan.consumed_at_ms is None
    assert latest["snapshot_revision"]["work"] != state["snapshot_revision"]["work"]


async def test_auto_snapshot_reports_failed_put_without_waiting_for_business_consumption(db):
    line = WorkLine(line_code="AUTO", line_name="自动线", business_code="smt_auto")
    db.add(line)
    await db.flush()
    task = _task("put-task", line, "outbound", "EXECUTING")
    db.add(task)
    await db.flush()
    work = _bin(task)
    db.add(work)
    await db.flush()
    for index, result in enumerate(("FAILED", "SUCCESS"), start=1):
        grant = AutoOutboundDecisionRound(
            task_id=task.task_id,
            purpose="WORK_PLAN",
            bin_work_id=work.id,
            stage_key="plan",
            round_no=index,
            operation="outbound.bin.work_plan@v1",
            operation_id=f"put-plan-{index}",
            message_id=index,
            request_data={},
            unresolved=False,
        )
        db.add(grant)
        await db.flush()
        code = f"put-{result}"
        db.add_all(_command(code, result_received=True, applied=True, result=result))
        db.add(
            AutoOutboundPlate(
                task_id=task.task_id,
                bin_work_id=work.id,
                grant_kind="READY",
                grant_round_id=grant.id,
                grant_snapshot={},
                source_locator={
                    "type": "BIN_CELL",
                    "bin_code": work.bin_code,
                    "cell_id": str(index),
                },
                source_params={},
                source_arrival_snapshot={},
                pick_call_key=f"pick-{index}",
                put_call_key=code,
                put_command_code=code,
            )
        )
    await db.flush()
    snapshot = SmtAutoSnapshotFields.model_validate(await read_snapshot(db, line, {"work"}))
    plates = {plate.put.command_code: plate for plate in snapshot.work.groups[0].plates}

    failed = plates["put-FAILED"]
    assert failed.put.applied_result_id == "put-FAILED-result"
    assert failed.put.consumed_at_ms is None
    assert (failed.stage, failed.waiting_for) == ("PUT_FAILED", None)
    assert plates["put-SUCCESS"].waiting_for == "WES_APPLY_RESULT"
