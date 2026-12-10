import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, select, text

from app.http_client import DeliveryState, FailureKind, HttpResult
from app.integrations import history
from app.integrations.http_exchanges import cleanup_exchanges, reconcile_outbound
from app.models import ReliableDeliveryAttempt, ReliableMessage, TransportTask
from app.reliable import MessageDraft, Outbox
from app.reliable.config import TargetConfig
from app.reliable.sender import Sender
from app.reliable.store import MessageStore
from app.reliable.testing import ScriptedHttpClient
from tests.helpers import OpaqueHistoryAdapter, seed_transport_task


async def test_runtime_evidence_survives_projection_recovery(storage):
    rig = storage
    target = TargetConfig(rig.target.name, rig.target.base_url, "wms-decisions")
    rig.outbox.targets[target.name] = target
    rig.outbox.adapters[target.protocol] = rig.adapter
    async with rig.factory.begin() as session:
        await rig.outbox.enqueue(session, rig.draft())
    (claim,) = await rig.store.claim(1, {target.name: target})
    request = replace(claim, request=OpaqueHistoryAdapter().build_request(claim.message, target))
    assert await rig.store.before_send(request, target)
    async with rig.factory.begin() as session:
        assert await rig.outbox.settle(session, target.name, "opaque", "id")
    await reconcile_outbound(rig.factory, now=rig.clock())
    async with rig.factory() as session:
        row = (
            await session.execute(
                text(
                    "SELECT attempt_state, close_reason, request_wire FROM wms_http_exchange "
                    "WHERE message_id=:id"
                ),
                {"id": claim.message_id},
            )
        ).one()
        assert row == ("DELIVERY_UNKNOWN", "SETTLED_BY_CALLBACK", request.request.body)


async def test_cleanup_protects_owned_runtime_evidence(storage, delivered):
    from app.businesses.coarse_sorting.request.inbound_coarse_sorting_validate_bind_v1 import (
        ValidateBind,
    )
    from app.core.identifiers import uuid7
    from app.integrations.history import SourceRef, link_source
    from app.integrations.wms_request import ADAPTERS, WmsRequests

    rig = storage
    target = TargetConfig(rig.target.name, rig.target.base_url, "wms-decisions")
    rig.outbox.targets[target.name] = target
    rig.outbox.adapters[target.protocol] = ADAPTERS[target.protocol]
    wms = WmsRequests(
        rig.outbox,
        owner_domain="coarse_sorting",
        contract_consumers=lambda _: {"coarse_sorting"},
    )
    async with rig.factory.begin() as session:
        handle = await wms.send(
            session,
            ValidateBind(workline_code="A", barcode="B", reel_diameter=7, reel_thickness=15),
            operation_id=str(uuid7()),
        )
        await link_source(
            session,
            source=SourceRef("WMS_MESSAGE", str(handle.message_id)),
            owner_domain="coarse_sorting",
            reference_kind="BUSINESS_TASK",
            namespace="coarse_sorting",
            value="owner-1",
            relation_role="OWNER",
            at=rig.clock(),
        )
    (claim,) = await rig.store.claim(1, {target.name: target})
    request = replace(
        claim, request=rig.outbox.adapters[target.protocol].build_request(claim.message, target)
    )
    assert await rig.store.before_send(request, target)
    await rig.store.finish(claim, delivered)
    await reconcile_outbound(rig.factory, now=rig.clock())
    await cleanup_exchanges(rig.factory, 90, now=rig.clock() + timedelta(days=91))
    async with rig.factory() as session:
        assert await session.get(ReliableMessage, handle.message_id) is not None
        assert (
            await session.scalar(
                text("SELECT count(*) FROM reliable_delivery_attempt WHERE message_id=:id"),
                {"id": handle.message_id},
            )
            == 1
        )


async def test_projection_failure_is_atomic_and_retryable(storage, monkeypatch):
    rig = storage
    target = TargetConfig(rig.target.name, rig.target.base_url, "wms-decisions")
    rig.outbox.targets[target.name] = target
    rig.outbox.adapters[target.protocol] = rig.adapter
    async with rig.factory.begin() as session:
        await rig.outbox.enqueue(session, rig.draft())
    (claim,) = await rig.store.claim(1, {target.name: target})
    request = replace(claim, request=OpaqueHistoryAdapter().build_request(claim.message, target))
    assert await rig.store.before_send(request, target)
    async with rig.factory.begin() as session:
        assert await rig.outbox.settle(session, target.name, "opaque", "id")

    def fail_projection(conn, cursor, statement, parameters, context, many):
        if "INSERT INTO" in statement and "wms_http_exchange" in statement:
            raise ConnectionError("projection failure")

    event.listen(rig.engine.sync_engine, "before_cursor_execute", fail_projection)
    try:
        with pytest.raises(ConnectionError, match="projection failure"):
            await reconcile_outbound(rig.factory, now=rig.clock())
    finally:
        event.remove(rig.engine.sync_engine, "before_cursor_execute", fail_projection)
    await reconcile_outbound(rig.factory, now=rig.clock())
    async with rig.factory() as session:
        assert (
            await session.scalar(
                text("SELECT close_reason FROM wms_http_exchange WHERE message_id=:id"),
                {"id": claim.message_id},
            )
            == "SETTLED_BY_CALLBACK"
        )


@pytest.mark.parametrize("headers_only", [True])
async def test_unavailable_response_evidence_is_retained(storage, headers_only):
    rig = storage
    target = TargetConfig(rig.target.name, rig.target.base_url, "wms-decisions")
    adapters = {target.protocol: OpaqueHistoryAdapter()}
    outbox = Outbox({target.name: target}, adapters, records=history)
    async with rig.factory.begin() as session:
        handle = await outbox.enqueue(
            session, MessageDraft(target.name, target.protocol, "no-response", b"wire")
        )
    peer = ScriptedHttpClient(
        HttpResult(
            DeliveryState.DELIVERY_UNKNOWN if headers_only else DeliveryState.NOT_SENT,
            FailureKind.READ_TIMEOUT if headers_only else FailureKind.CONNECT_ERROR,
            503 if headers_only else None,
            (),
            None,
        )
    )
    sender = Sender(
        MessageStore(rig.factory, records=history), outbox.targets, adapters, {target.name: peer}
    )
    try:
        assert await sender.tick() == 1
        await asyncio.wait_for(asyncio.gather(*tuple(sender.inflight)), 5)
    finally:
        await sender.aclose()
    async with rig.factory() as session:
        attempt = await session.scalar(
            select(ReliableDeliveryAttempt).where(
                ReliableDeliveryAttempt.message_id == handle.message_id
            )
        )
        assert attempt.response_state == "RESPONSE_INCOMPLETE"
        assert attempt.response_wire is None


async def test_adopted_transport_payload_keeps_canonical_evidence(callback_store):
    from app.core.identifiers import uuid7
    from app.integrations.wms_callback import receive
    from app.integrations.wms_transport import RackPosition
    from app.integrations.wms_transport.wire import move_rack_data

    frozen = move_rack_data("R1", RackPosition("FROM"), RackPosition("TO"), "90", "CTU03")
    task_id = "transport-" + str(uuid7())
    async with callback_store.begin() as session:
        await seed_transport_task(
            session,
            TransportTask(
                client_request_id=str(uuid7()),
                transport_task_id=task_id,
                operation_id=str(uuid7()),
                kind=frozen["kind"],
                input_digest="a" * 64,
                workline_id="line",
                created_at=datetime.now(UTC),
                frozen=frozen,
            ),
        )
    outcome = {
        "transport_task_id": task_id,
        "kind": "RACK_MOVE",
        "outcome_revision": 1,
        "rack_id": "R1",
        "status": "SUCCEEDED",
        "final_position": {"kind": "RACK_POSITION", "location_code": "TO"},
    }
    envelope = json.dumps(
        {
            "operation": "transport.task.resulted@v1",
            "operation_id": str(uuid7()),
            "timestamp": 1,
            "data": outcome,
        }
    ).encode()
    async with callback_store.begin() as session:
        assert (await receive(session, envelope)).status_code == 202
    async with callback_store() as session:
        task = await session.scalar(
            select(TransportTask).where(TransportTask.transport_task_id == task_id)
        )
        assert task.applied_outcome["transport_task_id"] == task_id
        assert task.applied_outcome["kind"] == outcome["kind"]
        assert task.applied_outcome["final_position"] == outcome["final_position"]
        assert task.applied_outcome_revision == 1
