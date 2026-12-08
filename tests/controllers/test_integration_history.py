from datetime import UTC, datetime
from hashlib import sha256

import pytest
from sqlalchemy import select

from app.core.identifiers import uuid7
from app.models import AuditLog, EcsHttpExchange


async def test_history_routes_require_authentication(client):
    for path in (
        "/integrations/exchanges",
        f"/integrations/exchanges/{uuid7()}",
        f"/integrations/exchanges/{uuid7()}/records",
        f"/integrations/records/{uuid7()}/body",
        f"/integrations/diagnostics?peer=WMS&reference={uuid7()}",
        f"/integrations/http-exchanges/WMS/{uuid7()}/request",
    ):
        assert (await client.get("/api/v1" + path)).status_code == 401


async def test_history_permission_guards_every_metadata_route(client, admin):
    from app.main import app
    from app.models import Permission, Role, role_permission

    async with app.state.audit_session_factory.begin() as session:
        permission_id = await session.scalar(
            select(Permission.id).where(Permission.code == "integration:history:read")
        )
        role_id = await session.scalar(select(Role.id).where(Role.name == "admin"))
        assert permission_id is not None and role_id is not None
        await session.execute(
            role_permission.delete().where(
                role_permission.c.role_id == role_id,
                role_permission.c.permission_id == permission_id,
            )
        )
    for path in (
        "/integrations/exchanges",
        f"/integrations/exchanges/{uuid7()}",
        f"/integrations/exchanges/{uuid7()}/records",
        f"/integrations/diagnostics?peer=WMS&reference={uuid7()}",
    ):
        response = await client.get("/api/v1" + path, headers=admin)
        assert response.status_code == 403, response.text


async def test_payload_permission_and_metadata_only_audit(
    client, admin, callback_db, monkeypatch, caplog
):
    from app.main import app
    from app.models import Permission, Role, role_permission

    audit_factory = app.state.audit_session_factory
    monkeypatch.setattr(app.state, "integration_history_session_factory", callback_db)
    exchange_id = uuid7()
    wire = b"PRIVATE_BODY"
    async with callback_db.begin() as session:
        session.add(
            EcsHttpExchange(
                id=exchange_id,
                initiator="PEER",
                interaction_kind="EVENT",
                traffic_source="PEER",
                started_at=datetime.now(UTC),
                http_method="POST",
                endpoint_path="/events",
                request_wire=wire,
                request_wire_state="FULL",
                request_wire_sha256=sha256(wire).hexdigest(),
                request_wire_bytes=len(wire),
                response_wire_state="UNAVAILABLE",
                attempt_state="OPEN",
                command_code="test",
            )
        )
    async with audit_factory.begin() as session:
        permission = await session.scalar(
            select(Permission).where(Permission.code == "integration:payload:read")
        )
        role_id = await session.scalar(select(Role.id).where(Role.name == "admin"))
        await session.execute(
            role_permission.delete().where(
                role_permission.c.role_id == role_id,
                role_permission.c.permission_id == permission.id,
            )
        )
    path = f"/api/v1/integrations/http-exchanges/ECS/{exchange_id}/request"
    assert (await client.get(path, headers=admin)).status_code == 403
    async with audit_factory.begin() as session:
        await session.execute(
            role_permission.insert().values(role_id=role_id, permission_id=permission.id)
        )
    answer = await client.get(path, headers=admin)
    assert answer.status_code == 200 and answer.content == wire
    assert answer.headers["content-type"] == "application/octet-stream"
    assert answer.headers["x-integration-body-state"] == "FULL"
    async with audit_factory() as session:
        rows = list(
            await session.scalars(
                select(AuditLog).where(AuditLog.action == "integration:payload:read")
            )
        )
        assert len(rows) == 1 and rows[0].resource_id is None
        assert rows[0].detail["record_id"] == str(exchange_id)
        assert "body" not in rows[0].detail and "PRIVATE_BODY" not in str(rows[0].detail)

    def failed_audit():
        raise RuntimeError("PRIVATE_AUDIT_FAILURE")

    monkeypatch.setattr(app.state, "audit_session_factory", failed_audit)
    unchanged = await client.get(path, headers=admin)
    assert unchanged.status_code == 200 and unchanged.content == wire
    assert "PRIVATE_AUDIT_FAILURE" not in caplog.text and "PRIVATE_BODY" not in caplog.text
    async with audit_factory.begin() as session:
        await session.execute(
            role_permission.delete().where(
                role_permission.c.role_id == role_id,
                role_permission.c.permission_id == permission.id,
            )
        )


async def test_history_detail_reads_one_independent_read_only_snapshot(
    client, admin, callback_db, monkeypatch
):
    from sqlalchemy import text, update

    from app.integrations import history as records
    from app.main import app
    from app.models import ReliableMessage
    from app.reliable import MessageDraft, Outbox
    from app.reliable.config import TargetConfig
    from app.services import integration_history_service as history
    from tests.helpers import OpaqueHistoryAdapter

    if callback_db.kw["bind"].dialect.name != "postgresql":
        pytest.skip("PostgreSQL read-only repeatable-read snapshot")
    monkeypatch.setattr(app.state, "integration_history_session_factory", callback_db)
    outbox = Outbox(
        {"history-rr": TargetConfig("history-rr", "http://example.test", "opaque")},
        {"opaque": OpaqueHistoryAdapter()},
        records=records,
    )
    async with callback_db.begin() as session:
        message = await outbox.enqueue(
            session, MessageDraft("history-rr", "opaque", str(uuid7()), b"frozen")
        )
        root_id = (await session.get(ReliableMessage, message.message_id)).exchange_id
        request_wire = b"frozen"
        response_wire = b""
        session.add(
            EcsHttpExchange(
                id=root_id,
                initiator="WES",
                interaction_kind="COMMAND",
                traffic_source="MOCK",
                started_at=datetime.now(UTC),
                http_method="POST",
                endpoint_path="/commands",
                request_wire=request_wire,
                response_wire=response_wire,
                request_wire_state="FULL",
                response_wire_state="FULL",
                request_wire_sha256=sha256(request_wire).hexdigest(),
                response_wire_sha256=sha256(response_wire).hexdigest(),
                request_wire_bytes=len(request_wire),
                response_wire_bytes=len(response_wire),
                attempt_state="OPEN",
                command_code="history-rr",
            )
        )
    original = history._summaries
    changed = False

    async def during_snapshot(session, rows):
        nonlocal changed
        assert await session.scalar(text("SHOW transaction_isolation")) == "repeatable read"
        assert await session.scalar(text("SHOW transaction_read_only")) == "on"
        if not changed:
            async with callback_db.begin() as writer:
                await writer.execute(
                    update(EcsHttpExchange)
                    .where(EcsHttpExchange.id == root_id)
                    .values(
                        response_wire=None,
                        response_wire_state="UNAVAILABLE",
                        response_wire_sha256=None,
                        response_wire_bytes=None,
                    )
                )
                await writer.execute(
                    update(ReliableMessage)
                    .where(ReliableMessage.id == message.message_id)
                    .values(status="DONE")
                )
            changed = True
        return await original(session, rows)

    monkeypatch.setattr(history, "_summaries", during_snapshot)
    path = f"/api/v1/integrations/exchanges/{root_id}"
    first = await client.get(path, headers=admin)
    assert first.status_code == 200, first.text
    assert first.json()["coverage"] == "DECLARED" and first.json()["delivery"]["state"] == "PENDING"
    second = await client.get(path, headers=admin)
    assert second.status_code == 200
    assert second.json()["coverage"] == "PARTIAL" and second.json()["delivery"]["state"] == "DONE"


async def test_diagnostics_finds_unmatched_ecs_callback_and_keeps_wire_out_of_summary(
    client, admin, callback_db, monkeypatch
):
    from types import SimpleNamespace

    from app.main import app

    monkeypatch.setattr(app.state, "integration_history_session_factory", callback_db)
    monkeypatch.setattr(app.state, "ecs_commands", SimpleNamespace(), raising=False)
    payload = {
        "command_code": str(uuid7()),
        "device_code": "D1",
        "result": "SUCCESS",
        "finish_time": 1,
        "data": {"note": "private-example"},
    }
    callback = await client.post("/api/v1/callback/result", json=payload)
    assert callback.status_code == 404
    response = await client.get(
        "/api/v1/integrations/diagnostics",
        headers=admin,
        params={"peer": "ECS", "reference": payload["command_code"]},
    )
    assert response.status_code == 200
    assert "private-example" not in response.text
    result = response.json()
    assert result["runtime"] == []
    [row] = result["items"]
    assert row["http_status"] == 404 and row["reason_code"] == "COMMAND_NOT_FOUND"
    assert row["initiator"] == "PEER" and "direction" not in row
    wire = await client.get(
        f"/api/v1/integrations/http-exchanges/ECS/{row['id']}/response", headers=admin
    )
    assert wire.content == callback.content
    data = await client.get(
        f"/api/v1/integrations/http-exchanges/ECS/{row['id']}/request",
        headers=admin,
        params={"representation": "payload"},
    )
    assert data.status_code == 200 and data.json() == payload["data"]
    async with app.state.audit_session_factory() as session:
        audits = (
            await session.scalars(select(AuditLog).where(AuditLog.resource == "http_exchange"))
        ).all()
    assert {
        (entry.detail["side"], entry.detail["representation"])
        for entry in audits
        if entry.detail["record_id"] == row["id"]
    } == {("request", "payload"), ("response", "wire")}
    assert "private-example" not in str([entry.detail for entry in audits])
