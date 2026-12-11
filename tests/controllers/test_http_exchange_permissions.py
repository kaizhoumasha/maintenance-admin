import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy import select

from app.core.identifiers import uuid7
from app.models import (
    AuditLog,
    CallbackReceipt,
    EcsHttpExchange,
    Permission,
    Role,
    TransportHttpExchange,
    WmsHttpExchange,
    role_permission,
)


async def test_runtime_exchange_query_and_body_permission(pg_sessions, client, admin, monkeypatch):
    from app.main import app
    from app.models import ReliableMessage

    monkeypatch.setattr(app.state, "integration_history_session_factory", pg_sessions)
    wms_id, ecs_id, transport_id = str(uuid7()), str(uuid7()), "transport-" + str(uuid7())
    receipt_only_id = str(uuid7())
    wire = b'{"data":{"private":"fixture-body"}}'
    payload = {"private": "fixture-body"}
    now = datetime.now(UTC)
    details = dict(
        initiator="PEER",
        traffic_source="PEER",
        started_at=now,
        finished_at=now,
        http_method="POST",
        endpoint_path="/callbacks",
        trace_id="trace-fixture",
        request_wire=wire,
        request_wire_state="FULL",
        request_wire_sha256=sha256(wire).hexdigest(),
        request_wire_bytes=len(wire),
        request_payload=payload,
        response_wire=b"",
        response_wire_state="FULL",
        response_wire_sha256=sha256(b"").hexdigest(),
        response_wire_bytes=0,
        attempt_state="RESPONSE_PREPARED",
        http_status=422,
        reason_code="INVALID_ENVELOPE",
    )
    attempts = {
        "WMS": WmsHttpExchange(
            id=uuid7(),
            operation_id=UUID(wms_id),
            operation="test@v1",
            interaction_kind="CALLBACK",
            **details,
        ),
        "ECS": EcsHttpExchange(
            id=uuid7(), command_code=ecs_id, interaction_kind="RESULT", **details
        ),
        "TRANSPORT": TransportHttpExchange(
            id=uuid7(),
            transport_task_id=transport_id,
            interaction_kind="RESULT_CALLBACK",
            task_match_state="UNMATCHED",
            **details,
        ),
    }
    replay_id = uuid7()
    operation = "sorting.task.prepare@v1"
    async with pg_sessions.begin() as session:
        session.add_all(attempts.values())
        session.add_all(
            CallbackReceipt(
                receipt_id=receipt_id,
                id=uuid7(),
                operation="test@v1",
                operation_id=operation_id,
                protocol="wms-callback",
                active=True,
                raw_digest=sha256(wire).hexdigest(),
                compare_mode="RAW",
                status_code=200,
                resp_timestamp=int(now.timestamp() * 1000),
                created_at=now,
            )
            for receipt_id, operation_id in ((1201, wms_id), (1202, receipt_only_id))
        )
        attempts["WMS"].receipt_id = 1201
        session.add(
            WmsHttpExchange(
                id=replay_id,
                operation_id=UUID(wms_id),
                operation="test@v1",
                interaction_kind="CALLBACK",
                replayed_from_id=attempts["WMS"].id,
                **details,
            )
        )
        session.add(
            ReliableMessage(
                target="isolated",
                operation="fixture@v1",
                operation_id=wms_id,
                business_key=transport_id,
                status="DONE",
                exchange_id=uuid7(),
                request_record_id=uuid7(),
                frozen_request_wire=b'{"request":1}',
                terminal_response_wire=b'{"response":2}',
                last_response_wire=b'{"last":3}',
                created_at=now,
                updated_at=now,
                next_attempt_at=now,
            )
        )
        message = ReliableMessage(
            target="wms-decisions",
            operation=operation,
            operation_id=wms_id,
            protocol="wms-decisions",
            status="DONE",
            exchange_id=uuid7(),
            request_record_id=uuid7(),
            frozen_request_wire=json.dumps(
                dict(operation=operation, operation_id=wms_id, timestamp=10, data={})
            ).encode(),
            terminal_response_wire=json.dumps(
                dict(operation_id=wms_id, code="PREPARE_ACCEPTED", timestamp=11, data={})
            ).encode(),
            terminal_response_at=now,
            last_http_status=202,
            last_verdict="DELIVERED",
            created_at=now,
            updated_at=now,
            next_attempt_at=now,
        )
        session.add(message)
    from app.services import dev_submit_service, dev_wms_request_service

    async with pg_sessions() as session:
        for row in (
            (await dev_wms_request_service.message_status(session, wms_id))[0],
            (await dev_submit_service.message_status(session, transport_id))[0],
        ):
            assert (row.request, row.response, row.last_response) == (
                {"request": 1},
                {"response": 2},
                {"last": 3},
            )
    root = "/api/v1/integrations"
    for peer, reference in (("WMS", wms_id), ("ECS", ecs_id), ("TRANSPORT", transport_id)):
        result = await client.get(
            root + "/diagnostics", headers=admin, params={"peer": peer, "reference": reference}
        )
        assert result.status_code == 200, result.text
        [record] = [row for row in result.json()["items"] if row["id"] == str(attempts[peer].id)]
        assert record["initiator"] == "PEER" and "direction" not in record
        assert "fixture-body" not in result.text
        if peer == "WMS":
            outbound, inbound = result.json()["runtime"]
            assert (outbound["message_id"], outbound["operation"], outbound["initiator"]) == (
                message.id,
                operation,
                "WES",
            )
            assert (
                outbound["delivery_status"],
                outbound["response_state"],
                outbound["protocol_code"],
            ) == ("DONE", "VALID", "PREPARE_ACCEPTED")
            assert (inbound["receipt_id"], inbound["initiator"]) == (1201, "PEER")
        params = {
            "peer_system": peer,
            "identity_value": reference,
            "start": 1,
            "end": 1,
            "initiator": "PEER",
        }
        listed = await client.get(root + "/exchanges", headers=admin, params=params)
        assert listed.status_code == 200, listed.text
        item = listed.json()["items"][0]
        if peer == "WMS":
            next_page = await client.get(
                root + "/exchanges",
                headers=admin,
                params={**params, "start": 2, "end": 2},
            )
            assert next_page.status_code == 200 and len(next_page.json()["items"]) == 1
            assert next_page.json()["items"][0]["id"] != item["id"]
        assert item["reason_code"] == "INVALID_ENVELOPE"
        assert item["initiator"] == "PEER" and "direction" not in item
        unmatched = await client.get(
            root + "/exchanges", headers=admin, params={**params, "initiator": "WES"}
        )
        assert unmatched.status_code == 200 and unmatched.json()["items"] == []
    receipt_only = await client.get(
        root + "/diagnostics",
        headers=admin,
        params={"peer": "WMS", "reference": receipt_only_id},
    )
    assert receipt_only.status_code == 200, receipt_only.text
    assert receipt_only.json()["items"] == []
    assert receipt_only.json()["runtime"][0]["receipt_id"] == 1202
    exchange_id = str(attempts["WMS"].id)
    detail = await client.get(f"{root}/exchanges/{exchange_id}", headers=admin)
    assert detail.status_code == 200, detail.text
    assert detail.json()["receipt_id"] == 1201
    assert detail.json()["initiator"] == "PEER" and "direction" not in detail.json()
    assert any(
        ref["exchange_id"] == str(replay_id) and ref["related_exchange_id"] == exchange_id
        for ref in detail.json()["references"]
    )
    timeline = await client.get(f"{root}/exchanges/{exchange_id}/records", headers=admin)
    assert timeline.status_code == 200, timeline.text
    assert "fixture-body" not in timeline.text
    rows = {row["side"]: row for row in timeline.json()["items"]}
    assert rows["request"]["id"] == detail.json()["request_record_id"]
    assert rows["response"]["id"] == detail.json()["current_response_record_id"]
    assert all(row["initiator"] == "PEER" and "direction" not in row for row in rows.values())
    filtered = await client.get(
        f"{root}/exchanges/{exchange_id}/records",
        headers=admin,
        params={
            "filter": json.dumps(
                {
                    "conditions": [
                        {"field": "initiator", "op": "eq", "value": "PEER"},
                        {"field": "record_kind", "op": "eq", "value": "RESPONSE_PREPARED"},
                    ]
                }
            )
        },
    )
    assert filtered.status_code == 200 and filtered.json()["items"] == [rows["response"]]
    paths = {
        side: f"{root}/http-exchanges/WMS/{exchange_id}/{side}" for side in ("request", "response")
    }
    auth_factory = app.state.audit_session_factory
    async with auth_factory.begin() as session:
        permission = await session.scalar(
            select(Permission.id).where(Permission.code == "integration:payload:read")
        )
        role = await session.scalar(select(Role.id).where(Role.name == "admin"))
        await session.execute(
            role_permission.delete().where(
                role_permission.c.role_id == role, role_permission.c.permission_id == permission
            )
        )
    assert (await client.get(paths["request"], headers=admin)).status_code == 403
    assert (
        await client.get(
            f"{root}/http-exchanges/WMS/{exchange_id}/request",
            headers=admin,
            params={"representation": "payload"},
        )
    ).status_code == 403
    async with auth_factory.begin() as session:
        assert (
            await session.scalar(
                select(AuditLog.id).where(AuditLog.action == "integration:payload:read")
            )
            is None
        )
        await session.execute(
            role_permission.insert().values(role_id=role, permission_id=permission)
        )
    request_body = await client.get(paths["request"], headers=admin)
    assert (
        request_body.content == wire and request_body.headers["x-integration-body-state"] == "FULL"
    )
    response_body = await client.get(paths["response"], headers=admin)
    assert response_body.status_code == 200 and response_body.content == b""
    structured = await client.get(
        f"{root}/http-exchanges/WMS/{exchange_id}/request",
        headers=admin,
        params={"representation": "payload"},
    )
    assert structured.json() == payload
    async with auth_factory() as session:
        logs = (
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "integration:payload:read")
            )
        ).all()
        assert len(logs) == 3
        assert all("fixture-body" not in str(log.detail) and log.user_id for log in logs)
        assert all(
            log.detail["exchange_id"] == exchange_id and log.detail["peer"] == "WMS" for log in logs
        )
        by_path = {log.detail["route"]: log for log in logs}
        payload_read = by_path[f"{root}/http-exchanges/{{peer}}/{{exchange_id}}/{{side}}"]
        assert payload_read.detail["side"] == "request"
        assert payload_read.detail["representation"] == "payload"
        assert {log.detail["record_id"] for log in logs} == {
            rows["request"]["id"],
            rows["response"]["id"],
            exchange_id,
        }
