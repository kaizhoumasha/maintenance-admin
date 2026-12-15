from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.businesses._components.sorting_task.snapshot import read_open_task
from app.businesses.smt_manual.snapshot import _scans, read_snapshot


class _ScalarResult:
    def __init__(self, rows=()):
        self.rows = rows

    def all(self):
        return list(self.rows)


class _Session:
    def __init__(self):
        self.calls = []

    @staticmethod
    def line():
        return SimpleNamespace(
            id=3,
            business_code="smt_manual",
            line_code="KT16",
            line_name="KT16",
            is_enabled=True,
            version=1,
            device_bindings={},
            position_bindings={},
        )

    async def scalars(self, statement):
        self.calls.append(("scalars", str(statement)))
        return _ScalarResult()


class _TaskSession:
    def __init__(self):
        self.statements = []
        self.rows = ()

    async def execute(self, statement):
        self.statements.append(str(statement))
        return _ScalarResult(self.rows)


@pytest.mark.asyncio
async def test_task_selection_counts_in_database_and_limits_selected_row():
    session = _TaskSession()

    task, task_id, has_open, _ = await read_open_task(session, 3, business_code="smt_manual")

    assert task is None
    assert task_id is None
    assert has_open is False
    assert len(session.statements) == 1
    assert "LIMIT" in session.statements[0].upper()


# Value: protects=selected task projection and revisions;
# fails_when=fields or revisions are omitted;
# why_new=existing test only covers an empty queue; seam=none; no_claim=database ordering plan
@pytest.mark.asyncio
async def test_task_selection_prioritizes_active_execution():
    session = _TaskSession()
    session.rows = [
        SimpleNamespace(
            task_id="preparing",
            business_type="outbound",
            status="PREPARING",
            issued_timestamp=2,
            queue_revision=3,
            plan_revision=4,
        ),
        SimpleNamespace(
            task_id="queued",
            business_type="inbound",
            status="QUEUED",
            issued_timestamp=1,
            queue_revision=1,
            plan_revision=0,
        ),
    ]
    task, task_id, has_open, revision = await read_open_task(session, 3, business_code="smt_manual")

    assert task["task_id"] == "preparing"
    assert task_id == "preparing"
    assert has_open is True
    assert revision.startswith("preparing:3:4:PREPARING:2:")


@pytest.mark.asyncio
async def test_partial_positions_refresh_does_not_read_task_or_history():
    session = _Session()

    result = await read_snapshot(session, session.line(), {"positions"})

    assert result["positions"]
    assert result["task"] is None
    assert result["scans"] is None
    assert result["racks"] is None
    assert len(session.calls) == 1
    assert not any("sorting_task" in call[1] for call in session.calls if call[0] == "scalars")


@pytest.mark.asyncio
async def test_scan_history_groups_commands_by_original_event(db):
    import json

    from app.models import EcsCommand, EcsHttpExchange, EcsResultEvidence
    from app.models.http_exchange import ReliableDeliveryAttempt

    def at(seconds):
        return datetime.fromtimestamp(seconds, UTC)

    def exchange(kind, seconds, body, **extra):
        wire = json.dumps(body).encode()
        defaults = {
            "initiator": "PEER",
            "response_wire_state": "UNAVAILABLE",
            "attempt_state": "RESPONSE_PREPARED",
        }
        row = EcsHttpExchange(
            id=uuid4(),
            device_code="SCAN-1",
            interaction_kind=kind,
            traffic_source="PEER",
            started_at=at(seconds),
            finished_at=at(seconds),
            http_method="POST",
            endpoint_path="/callback",
            request_wire=wire,
            request_wire_state="FULL",
            request_wire_sha256=sha256(wire).hexdigest(),
            request_wire_bytes=len(wire),
            **(defaults | extra),
        )
        db.add(row)
        return row.id

    event_id = exchange(
        "EVENT",
        2,
        {"data": {"bin_code": "BIN-1"}},
        receipt_id=7,
        event_type="SCAN_COMPLETED",
        handling_outcome="ACCEPTED",
    )
    exchange(
        "EVENT",
        3,
        {"data": {"bin_code": "BIN-1"}},
        receipt_id=8,
        event_type="SCAN_COMPLETED",
        handling_outcome="ACCEPTED",
    )
    exchange(
        "EVENT",
        6,
        {"data": {"bin_code": "BIN-1"}},
        receipt_id=7,
        replayed_from_id=event_id,
        event_type="SCAN_COMPLETED",
        handling_outcome="REPLAYED",
    )
    report_id = exchange(
        "RESULT",
        4,
        {"result": "SUCCESS", "data": {"actual_qty": 1}},
        receipt_id=9,
        command_code="CMD-1",
        handling_outcome="ACCEPTED",
    )
    exchange(
        "RESULT",
        5,
        {"result": "FAILED"},
        receipt_id=10,
        command_code="CMD-1",
        handling_outcome="REJECTED",
    )
    command_id, ack_id = uuid4(), uuid4()
    ack_wire = b'{"code":200,"message":"ACK"}'
    exchange("COMMAND", 1, {"params": {"bin_code": "BIN-1"}}, command_code="CMD-1", initiator="WES")
    send_id = exchange(
        "COMMAND",
        3,
        {"params": {"bin_code": "BIN-1"}},
        command_code="CMD-1",
        initiator="WES",
        response_wire=ack_wire,
        response_wire_state="FULL",
        response_wire_sha256=sha256(ack_wire).hexdigest(),
        response_wire_bytes=len(ack_wire),
    )
    db.add(
        ReliableDeliveryAttempt(
            message_id=1,
            lease_id="lease",
            id=send_id,
            protocol="ecs-command",
            exchange_id=command_id,
            request_record_id=uuid4(),
            response_record_id=ack_id,
            operation="ecs.command",
            operation_id="CMD-1",
            peer_endpoint="http://ecs",
            traffic_source="PEER",
            http_method="POST",
            endpoint_path="/command",
            started_at=at(3),
            response_observed_at=at(4),
        )
    )
    exchange(
        "COMMAND",
        3,
        {"params": {"bin_code": "BIN-1"}},
        command_code="CMD-2",
        initiator="WES",
        attempt_state="NOT_SENT",
    )
    for code, event, parent, digest in (
        ("CMD-1", 7, None, "result-1"),
        ("CMD-2", 7, "CMD-1", None),
        ("LEGACY", None, None, None),
    ):
        wire = b'{"params":{"bin_code":"BIN-1"}}'
        db.add(
            EcsCommand(
                id=command_id if code == "CMD-1" else uuid4(),
                command_code=code,
                owner_domain="smt_manual",
                call_key=code,
                call_key_digest=code,
                input_raw=wire,
                request_wire=wire,
                request_sha256=sha256(wire).hexdigest(),
                device_code="SCAN-1",
                task_type="MOVE_FORWARD",
                route={},
                target="ecs",
                delivery_snapshot={},
                expires_at=at(60),
                created_at=at(3),
                status="PENDING",
                delivery_status="PENDING",
                blocked=False,
                needs_reconciliation=False,
                source_event_receipt_id=event,
                trigger_command_code=parent,
                trigger_result_id="result-1" if parent else None,
                dispatch_started_at=at(3) if code == "CMD-2" else None,
                applied_result_id=digest,
                ack_record_id=ack_id if code == "CMD-1" else None,
                ack_wire=ack_wire if code == "CMD-1" else None,
            )
        )
    db.add(
        EcsResultEvidence(
            command_code="CMD-1",
            semantic_digest="result-1",
            effective_payload={"result": "SUCCESS", "data": {"actual_qty": 1}},
            applied=True,
            http_status=200,
            response_wire=b"{}",
            response_sha256=sha256(b"{}").hexdigest(),
            occurred_at=at(4),
            receipt_id=9,
        )
    )
    await db.flush()
    line = SimpleNamespace(device_bindings={"SCAN1": "SCAN-1"})

    scans, _ = await _scans(db, line, 3)

    unlinked, linked = scans[0]["events"]
    assert unlinked["commands"] == []
    assert linked["event"]["exchange_id"] == event_id
    assert linked["event"]["data"] == {"bin_code": "BIN-1"}
    first, followup = linked["commands"]
    assert first["command_code"] == "CMD-1"
    assert first["submit"]["request"] == {
        "sent_at_ms": 3000,
        "exchange_id": send_id,
        "params": {"bin_code": "BIN-1"},
    }
    assert first["submit"]["ack"] == {
        "received_at_ms": 4000,
        "exchange_id": send_id,
        "payload": {"code": 200, "message": "ACK"},
    }
    assert first["callback"]["exchange_id"] == report_id
    assert first["callback"]["result"] == "SUCCESS"
    assert followup["trigger_command_code"] == "CMD-1"
    assert followup["submit"]["request"] == {
        "sent_at_ms": None,
        "exchange_id": None,
        "params": {"bin_code": "BIN-1"},
    }
    assert followup["submit"]["ack"] is None
    assert followup["callback"] is None


# Value: protects=stable empty rack buckets;
# fails_when=no jobs yields a missing or malformed projection;
# why_new=rack branch had no coverage; seam=none; no_claim=action state mapping with persisted rows
@pytest.mark.asyncio
async def test_rack_snapshot_has_empty_buckets_without_jobs():
    from app.businesses.smt_manual.snapshot import _racks

    class Session:
        async def scalars(self, statement):
            return _ScalarResult()

    line = SimpleNamespace(id=3, position_bindings={})
    racks, revision = await _racks(Session(), line)

    assert racks == {"FIVE_RACK": [], "TRANSFER_RACK": [], "RETURN_RACK": []}
    assert revision == "0"


@pytest.mark.asyncio
async def test_rack_action_reports_original_transport_exchange_times(db):
    from app.businesses.smt_manual.snapshot import _racks
    from app.models import TransportHttpExchange, TransportTask

    task_id = "transport-rack-enter"
    db.add(
        TransportTask(
            submission_exchange_id=uuid4(),
            client_request_id="rack-enter",
            transport_task_id=task_id,
            operation_id="submit-rack-enter",
            kind="RACK_MOVE",
            input_digest="a" * 64,
            workline_id="KT16",
            created_at=datetime.fromtimestamp(1, UTC),
            applied_result_receipt_id=5,
        )
    )
    wire = b"{}"

    def exchange(kind, seconds, **fields):
        at = datetime.fromtimestamp(seconds, UTC)
        row = TransportHttpExchange(
            id=uuid4(),
            transport_task_id=task_id,
            task_match_state="MATCHED",
            interaction_kind=kind,
            initiator="WES" if kind == "SUBMIT" else "PEER",
            traffic_source="PEER",
            started_at=at,
            finished_at=at,
            http_method="POST",
            endpoint_path="/transport",
            attempt_state="RESPONSE_PREPARED",
            request_wire=wire,
            request_wire_state="FULL",
            request_wire_sha256=sha256(wire).hexdigest(),
            request_wire_bytes=len(wire),
            **fields,
        )
        db.add(row)
        return row.id

    submit_id = exchange(
        "SUBMIT",
        2,
        message_id=4,
        lease_id="lease-1",
        protocol_verdict="DELIVERED",
        response_observed_at=datetime.fromtimestamp(3, UTC),
        response_wire_state="PURGED",
    )
    exchange("SUBMIT", 4, message_id=99, lease_id="other-lease", response_wire_state="UNAVAILABLE")
    report_id = exchange(
        "RESULT_CALLBACK",
        5,
        receipt_id=5,
        handling_outcome="ACCEPTED",
        response_wire_state="UNAVAILABLE",
    )
    exchange(
        "RESULT_CALLBACK",
        6,
        receipt_id=5,
        handling_outcome="REPLAYED",
        response_wire_state="UNAVAILABLE",
    )
    exchange(
        "RESULT_CALLBACK",
        7,
        receipt_id=7,
        handling_outcome="ACCEPTED",
        response_wire_state="UNAVAILABLE",
    )
    await db.flush()

    job = SimpleNamespace(
        id="job",
        point="KT16",
        rack_id="R1",
        initial_face="270",
        facts_revision=1,
        actual_face="270",
        actual_position=None,
    )
    action = SimpleNamespace(
        job_id=job.id,
        kind="ENTER",
        transport_task_id=task_id,
        submit_message_id=4,
    )

    class Session:
        execute = db.execute

        async def scalars(self, statement):
            if "rack_dispatch_job" in str(statement):
                return _ScalarResult([job])
            params = statement.compile().params.values()
            return _ScalarResult([action] if job.id in params or [job.id] in params else [])

    line = SimpleNamespace(id=3, position_bindings={"FIVE_RACK": "KT16"})
    racks, _ = await _racks(Session(), line)

    assert racks["FIVE_RACK"][0].enter.model_dump() == {
        "submit": {
            "request": {"at_ms": 2000, "exchange_id": submit_id},
            "response": {"at_ms": 3000, "exchange_id": None},
        },
        "callback": {"at_ms": 5000, "exchange_id": report_id},
    }


@pytest.mark.asyncio
async def test_snapshot_shows_recent_bin_moves_when_return_queue_is_empty(db):
    from app.models import TransportTask, WorkLine

    line = WorkLine(line_code="KT16", line_name="KT16", business_code="smt_manual")
    db.add(line)
    await db.flush()
    slot = {"kind": "RACK_BIN_SLOT", "rack_id": "R1", "rack_face": "90", "slot_id": "S1"}
    handoff = {"kind": "HANDOFF_POSITION", "location_code": "CNV0302"}
    for identifier, owner, workline, source, target in (
        ("feed", "smt_manual", str(line.id), slot, handoff),
        ("return", "smt_manual", str(line.id), handoff, slot),
        ("other-line", "smt_manual", str(line.id + 1), handoff, slot),
        ("other-business", "smt_auto", str(line.id), handoff, slot),
    ):
        db.add(
            TransportTask(
                submission_exchange_id=uuid4(),
                client_request_id=identifier,
                transport_task_id=identifier,
                operation_id=identifier,
                kind="BIN_MOVE",
                input_digest="a" * 64,
                workline_id=workline,
                owner_domain=owner,
                created_at=datetime.fromtimestamp(1, UTC),
                outcome_status="SUCCEEDED",
                frozen={"moves": [{"container_id": "BIN-1", "source": source, "target": target}]},
            )
        )
    await db.flush()

    snapshot = await read_snapshot(db, line, {"inlet", "outlet"})

    assert snapshot["outlet"]["bins"] == []
    assert snapshot["outlet"]["return_batch"] is None
    assert [row["transport_task_id"] for row in snapshot["inlet"]["bin_moves"]] == ["feed"]
    assert [row["transport_task_id"] for row in snapshot["outlet"]["bin_moves"]] == ["return"]
    assert snapshot["outlet"]["bin_moves"][0]["moves"] == [
        {"container_id": "BIN-1", "source": handoff, "target": slot}
    ]


@pytest.mark.asyncio
async def test_outlet_lists_unallocated_arrived_bins_in_fifo_order(db):
    from app.businesses._components.bin_roller.models import BinReturn
    from app.models import WorkLine

    line = WorkLine(line_code="KT16", line_name="KT16", business_code="smt_manual")
    db.add(line)
    await db.flush()
    for number, state, arrived, current in (
        (6, "READY", True, True),
        (3, "WAITING", True, True),
        (1, "WAITING", False, True),
        (2, "OBSERVED", True, True),
        (4, "READY", True, False),
        (5, "WAIT_FACT", True, True),
    ):
        db.add(
            BinReturn(
                id=str(number),
                owner_domain="smt_manual",
                work_line_id=line.id,
                scope_id="line-run",
                bin_code=f"BIN-{number}",
                return_state=state,
                is_current=current,
                scan3_event_id=number,
                scan3_visit_key=f"scan3-{number}",
                first_scan4_event_id=number + 10 if arrived else None,
                first_scan4_received_at=datetime.fromtimestamp(number, UTC) if arrived else None,
                fifo_visit_key=f"fifo-{number}" if arrived else None,
                transport_task_id="settling" if state == "WAIT_FACT" else None,
                client_request_id="settling" if state == "WAIT_FACT" else None,
                caller={"workline_id": str(line.id)} if state == "WAIT_FACT" else None,
            )
        )
    await db.flush()

    snapshot = await read_snapshot(db, line, {"outlet"})

    assert [row["bin_code"] for row in snapshot["outlet"]["bins"]] == ["BIN-3", "BIN-6"]
