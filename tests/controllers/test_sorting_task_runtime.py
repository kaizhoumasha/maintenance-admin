import json
from datetime import UTC, datetime, timedelta
from hashlib import sha256

from app.core.identifiers import uuid7
from app.main import app
from app.models import EcsCommand, EcsHttpExchange


def _exchange(kind, at, body, *, initiator="PEER", response=None, **extra):
    request_wire = json.dumps(body).encode()
    values = dict(
        id=uuid7(),
        initiator=initiator,
        traffic_source="PEER",
        interaction_kind=kind,
        started_at=at,
        finished_at=at,
        http_method="POST",
        endpoint_path="/runtime",
        request_wire=request_wire,
        request_wire_state="FULL",
        request_wire_sha256=sha256(request_wire).hexdigest(),
        request_wire_bytes=len(request_wire),
        request_payload=body,
        response_wire_state="UNAVAILABLE",
        attempt_state="RESPONSE_PREPARED",
        **extra,
    )
    if response is not None:
        response_wire = json.dumps(response).encode()
        values.update(
            response_wire=response_wire,
            response_wire_state="FULL",
            response_wire_sha256=sha256(response_wire).hexdigest(),
            response_wire_bytes=len(response_wire),
            response_payload=response,
            response_observed_at=at + timedelta(milliseconds=1),
        )
    return EcsHttpExchange(**values)


async def test_sorting_task_interaction_list_filters_and_detail_chain(client, admin, monkeypatch):
    monkeypatch.setattr(
        app.state, "integration_history_session_factory", app.state.audit_session_factory
    )
    event = _exchange(
        "EVENT",
        datetime.now(UTC),
        {"data": {"work_line_id": 7, "task_id": "TASK-1", "bin_code": "BIN-1"}},
        receipt_id=700,
        event_type="SCAN_COMPLETED",
        handling_outcome="ACCEPTED",
    )
    sibling_event = _exchange(
        "EVENT",
        event.started_at + timedelta(milliseconds=500),
        {"data": {"event_id": "SIBLING"}},
        receipt_id=700,
        event_type="SCAN_RECORDED",
        handling_outcome="ACCEPTED",
    )
    command_exchange = _exchange(
        "COMMAND",
        event.started_at + timedelta(seconds=1),
        {"params": {"bin_code": "BIN-1"}},
        initiator="WES",
        command_code="CMD-1",
        device_code="SCAN-1",
        task_type="MOVE_FORWARD",
        response={"code": 200},
    )
    result = _exchange(
        "RESULT",
        event.started_at + timedelta(seconds=2),
        {"result": "SUCCESS", "data": {"bin_code": "BIN-1"}},
        receipt_id=701,
        command_code="CMD-1",
        device_code="SCAN-1",
        handling_outcome="ACCEPTED",
    )
    async with app.state.audit_session_factory() as session:
        connection = await session.connection()
        await connection.run_sync(
            lambda sync: EcsHttpExchange.__table__.create(sync, checkfirst=True)
        )
        await session.commit()
    async with app.state.audit_session_factory.begin() as session:
        session.add_all((event, sibling_event, command_exchange, result))
        session.add(
            EcsCommand(
                id=command_exchange.id,
                command_code="CMD-1",
                owner_domain="smt_manual",
                call_key="CMD-1",
                call_key_digest="digest",
                input_raw=b"{}",
                request_wire=b"{}",
                request_sha256=sha256(b"{}").hexdigest(),
                device_code="SCAN-1",
                task_type="MOVE_FORWARD",
                route={},
                target="ecs",
                delivery_snapshot={},
                expires_at=event.started_at + timedelta(minutes=5),
                created_at=command_exchange.started_at,
                status="SUCCEEDED",
                delivery_status="DONE",
                blocked=False,
                needs_reconciliation=False,
                source_event_receipt_id=700,
                ack_record_id=uuid7(),
                ack_wire=b'{"code":200}',
            )
        )

    response = await client.get(
        "/api/v1/sorting-tasks/interactions?work_line_id=7&bin_code=BIN-1",
        headers=admin,
    )
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    interaction_id = response.json()["items"][0]["interaction_id"]

    detail = await client.get(f"/api/v1/sorting-tasks/interactions/{interaction_id}", headers=admin)
    assert detail.status_code == 200, detail.text
    steps = detail.json()["steps"]
    assert {step["step_type"] for step in steps} >= {
        "event",
        "wes_request",
        "wes_ack",
        "ecs_result",
    }
    assert all("payload" not in step for step in steps)

    command_detail = await client.get(
        f"/api/v1/sorting-tasks/interactions/{command_exchange.id}", headers=admin
    )
    assert command_detail.status_code == 200, command_detail.text
    assert sum(step["step_type"] == "event" for step in command_detail.json()["steps"]) == 2

    event_step = next(step for step in steps if step["step_type"] == "event")
    payload = await client.get(
        f"/api/v1/sorting-tasks/interactions/{interaction_id}/steps/{event_step['step_id']}/payload",
        headers=admin,
    )
    assert payload.status_code == 200, payload.text
    assert payload.json()["data"]["bin_code"] == "BIN-1"
