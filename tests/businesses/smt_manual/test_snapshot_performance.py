import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.businesses.smt_manual.snapshot import _scans, _task, read_snapshot


class _ScalarResult:
    def __init__(self, rows=()):
        self.rows = rows

    def all(self):
        return list(self.rows)


class _Session:
    def __init__(self):
        self.calls = []

    async def get(self, model, value):
        self.calls.append(("get", model.__name__))
        return SimpleNamespace(
            id=value,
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


class _HistorySession:
    def __init__(self, fixture):
        self.fixture = fixture
        self.calls = 0

    async def scalars(self, statement):
        self.calls += 1
        if self.calls == 1:
            return _ScalarResult([SimpleNamespace(id=7, device_code="SCAN-1")])
        if self.calls == 2:

            def created(value):
                return datetime.fromtimestamp(value / 1000, UTC)

            return _ScalarResult(
                [
                    SimpleNamespace(
                        device_code=self.fixture["command"]["device_code"],
                        interaction_kind=self.fixture["command"]["interaction_kind"],
                        command_code=self.fixture["command"]["command_code"],
                        started_at=created(self.fixture["command"]["created_at_ms"]),
                        response_observed_at=None,
                        request_payload=self.fixture["command"]["input"],
                        response_payload=None,
                    ),
                    SimpleNamespace(
                        device_code=self.fixture["event"]["device_code"],
                        interaction_kind=self.fixture["event"]["interaction_kind"],
                        command_code=None,
                        started_at=created(self.fixture["event"]["created_at_ms"]),
                        response_observed_at=None,
                        request_payload=self.fixture["event"]["event"],
                        response_payload={"code": 200, "message": "ACK"},
                    ),
                    SimpleNamespace(
                        device_code=self.fixture["result"]["device_code"],
                        interaction_kind=self.fixture["result"]["interaction_kind"],
                        command_code=self.fixture["result"]["command_code"],
                        started_at=created(self.fixture["result"]["created_at_ms"]),
                        response_observed_at=created(4000),
                        request_payload=self.fixture["result"]["response"],
                        response_payload={"code": 200, "message": "ACK"},
                    ),
                ]
            )


class _TaskSession:
    def __init__(self):
        self.statements = []
        self.rows = ()

    async def scalars(self, statement):
        self.statements.append(str(statement))
        return _ScalarResult(self.rows)


@pytest.mark.asyncio
async def test_task_selection_counts_in_database_and_limits_selected_row():
    session = _TaskSession()

    task, task_id, has_open, _ = await _task(session, 3)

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
    task, task_id, has_open, revision = await _task(session, 3)

    assert task["task_id"] == "preparing"
    assert task_id == "preparing"
    assert has_open is True
    assert revision.startswith("preparing:3:4:PREPARING:2:")


@pytest.mark.asyncio
async def test_partial_positions_refresh_does_not_read_task_or_history():
    session = _Session()

    result = await read_snapshot(session, 3, {"positions"})

    assert result["positions"]
    assert result["task"] is None
    assert result["scans"] is None
    assert result["racks"] is None
    assert len(session.calls) == 2
    assert not any("sorting_task" in call[1] for call in session.calls if call[0] == "scalars")


@pytest.mark.asyncio
async def test_scan_history_fixture_keeps_command_event_result_order():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "snapshot_history.json").read_text())
    session = _HistorySession(fixture)
    line = SimpleNamespace(device_bindings={"SCAN1": "SCAN-1"}, position_bindings={})

    scans, _ = await _scans(session, line, 3)

    assert [item["kind"] for item in scans[0]["interactions"]] == ["RESULT", "EVENT"]
    result = scans[0]["interactions"][0]
    assert result["body"] == fixture["command"]["input"]
    assert result["wes_request"] == fixture["command"]["input"]
    assert result["ecs_result"] == fixture["result"]["response"]
    assert result["ecs_ack"] is None
    assert scans[0]["interactions"][1]["body"] == fixture["event"]["event"]


@pytest.mark.asyncio
async def test_scan_history_reads_active_ecs_http_projection():
    class Session:
        def __init__(self):
            self.calls = 0

        async def scalars(self, statement):
            self.calls += 1
            if self.calls == 1:
                return _ScalarResult([SimpleNamespace(id=7, device_code="SCAN-1")])
            return _ScalarResult(
                [
                    SimpleNamespace(
                        device_code="SCAN-1",
                        interaction_kind="COMMAND",
                        command_code="CMD-1",
                        started_at=datetime.fromtimestamp(1, UTC),
                        response_observed_at=None,
                        request_payload={"device_code": "SCAN-1"},
                        response_payload={"code": 200, "message": "ACK"},
                    ),
                    SimpleNamespace(
                        device_code="SCAN-1",
                        interaction_kind="EVENT",
                        command_code=None,
                        started_at=datetime.fromtimestamp(2, UTC),
                        response_observed_at=None,
                        request_payload={"event_type": "SCAN_COMPLETED"},
                        response_payload={"code": 200, "message": "ACK"},
                    ),
                    SimpleNamespace(
                        device_code="SCAN-1",
                        interaction_kind="RESULT",
                        command_code="CMD-1",
                        started_at=datetime.fromtimestamp(3, UTC),
                        response_observed_at=datetime.fromtimestamp(4, UTC),
                        request_payload={"result": "SUCCESS"},
                        response_payload={"code": 200, "message": "ACK"},
                    ),
                ]
            )

    session = Session()
    line = SimpleNamespace(device_bindings={"SCAN1": "SCAN-1"}, position_bindings={})

    scans, _ = await _scans(session, line, 3)

    assert [item["kind"] for item in scans[0]["interactions"]] == ["RESULT", "EVENT"]
    result = scans[0]["interactions"][0]
    assert result["body"] == {"device_code": "SCAN-1"}
    assert result["wes_request"] == {"device_code": "SCAN-1"}
    assert result["ecs_ack"] == {"code": 200, "message": "ACK"}
    assert result["ecs_result"] == {"result": "SUCCESS"}
    assert scans[0]["interactions"][1]["body"] == {"event_type": "SCAN_COMPLETED"}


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
            params = statement.compile().params.values()
            if "KT16" in params:
                return _ScalarResult([job])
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
