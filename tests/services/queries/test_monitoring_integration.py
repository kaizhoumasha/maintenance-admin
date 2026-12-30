from datetime import UTC, datetime
from hashlib import sha256
from types import SimpleNamespace

from app.businesses._components.bin_roller.models import (
    BinPassage,
    BinReturn,
    FaceWork,
    WorklineState,
)
from app.businesses._components.rack_dispatch.models import RackAction, RackJob
from app.core.identifiers import uuid7
from app.models import (
    CallbackReceipt,
    EcsCommand,
    EcsHttpExchange,
    EcsResultEvidence,
    EcsSendEvidence,
    ReliableDeliveryAttempt,
    ReliableMessage,
    TransportHttpExchange,
    TransportTask,
    WmsHttpExchange,
)
from app.schemas.monitoring import MonitoringParams
from app.services.queries import (
    bin_roller,
    device_interaction,
    sorting_task,
    transport,
    wms_interaction,
)

NOW = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
WIRE = b'{"private":"do-not-return"}'


def _http_fields():
    return {
        "initiator": "WES",
        "traffic_source": "MOCK",
        "started_at": NOW,
        "finished_at": NOW,
        "http_method": "POST",
        "endpoint_path": "/fixture",
        "request_wire": WIRE,
        "request_wire_state": "FULL",
        "request_wire_sha256": sha256(WIRE).hexdigest(),
        "request_wire_bytes": len(WIRE),
        "response_wire_state": "UNAVAILABLE",
        "attempt_state": "RESPONSE_PREPARED",
        "http_status": 200,
        "protocol_verdict": "ACCEPTED",
    }


def _params(**values):
    return MonitoringParams(from_at=NOW.replace(hour=9), until_at=NOW.replace(hour=11), **values)


async def _seed_four_domains(db):
    transport_id = "transport-integration-1"
    operation_id = "operation-integration-1"
    task = TransportTask(
        id=1,
        submission_exchange_id=uuid7(),
        client_request_id="client-integration-1",
        transport_task_id=transport_id,
        operation_id=operation_id,
        kind="RACK_MOVE",
        input_digest="a" * 64,
        workline_id="12",
        station_id="station-1",
        owner_domain="smt_auto",
        created_at=NOW,
        cycle_id="cycle-1",
        frozen={
            "kind": "RACK_MOVE",
            "rack_id": "rack-1",
            "source": {"kind": "RACK_POSITION", "location_code": "KT11"},
            "target": {"kind": "ZONE", "location_code": "WH01"},
        },
        outcome_status="SUCCEEDED",
        submission_acceptance={
            "accepted_at": 1797933600000,
            "saved_at": 1797933600100,
            "response_code": "OK",
        },
        pending_outcome={"revision": 2},
        pending_result_receipt_id=801,
        applied_outcome={"revision": 1},
        applied_outcome_revision=1,
        applied_result_receipt_id=802,
        position_observation={"arrival_receipt_id": 803, "position": "RACK-A"},
    )
    job = RackJob(
        id="rack-job-1",
        owner_domain="smt_auto",
        work_line_id=12,
        source_kind="AUTO_INBOUND_SOURCE",
        source_ref="source-1",
        rack_id="rack-1",
        original_cycle_id="cycle-1",
        state="ACTIVE",
        pending=True,
    )
    action = RackAction(
        id="rack-action-1",
        job_id=job.id,
        owner_domain="smt_auto",
        work_line_id=12,
        ordinal=1,
        kind="ENTER",
        source_ref="source-1",
        phase="REGISTERED",
        completion_rule="APPLIED_RESULT",
        target={"rack_id": "rack-1"},
        transport_task_id=transport_id,
        submit_operation_id=operation_id,
    )
    message = ReliableMessage(
        target="wms-transport",
        operation="transport.task.submit@v1",
        operation_id=operation_id,
        protocol="wms-transport",
        business_key=transport_id,
        scope_owner="smt_auto",
        scope_kind="TASK",
        scope_id="sorting-auto-1",
        status="DONE",
        exchange_id=uuid7(),
        request_record_id=uuid7(),
        frozen_request_wire=WIRE,
        frozen_request_sha256=sha256(WIRE).hexdigest(),
        created_at=NOW,
        updated_at=NOW,
        next_attempt_at=NOW,
    )
    attempt = ReliableDeliveryAttempt(
        message_id=1,
        lease_id="lease-integration-1",
        id=uuid7(),
        protocol="wms-transport",
        exchange_id=uuid7(),
        request_record_id=uuid7(),
        operation="transport.task.submit@v1",
        operation_id=operation_id,
        business_key=transport_id,
        peer_endpoint="http://wms.test/transport",
        traffic_source="MOCK",
        http_method="POST",
        endpoint_path="/transport",
        started_at=NOW,
        finished_at=NOW,
        attempt_state="RESPONSE_PREPARED",
        response_http_status=200,
        response_verdict="ACCEPTED",
    )
    transport_exchange = TransportHttpExchange(
        id=uuid7(),
        transport_task_id=transport_id,
        task_match_state="MATCHED",
        interaction_kind="SUBMIT",
        **_http_fields(),
    )
    result_exchange = TransportHttpExchange(
        id=uuid7(),
        transport_task_id=transport_id,
        task_match_state="MATCHED",
        interaction_kind="RESULT_CALLBACK",
        **_http_fields(),
    )
    position_exchange = TransportHttpExchange(
        id=uuid7(),
        transport_task_id=transport_id,
        task_match_state="MATCHED",
        interaction_kind="POSITION_CALLBACK",
        **_http_fields(),
    )

    scope = "scope-integration-1"
    passage = BinPassage(
        id="passage-1",
        owner_domain="smt_auto",
        work_line_id=12,
        scope_id=scope,
        scope_kind="TASK",
        bin_code="bin-1",
        scan2_event_id=101,
        scan2_visit_key="visit-2",
        release_command_code="RELEASE-1",
        release_consumed_result_id="release-result-1",
        close_reason="RELEASED",
        closed_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    line_passage = BinPassage(
        id="line-passage-1",
        owner_domain="smt_auto",
        work_line_id=12,
        scope_id=scope,
        scope_kind="LINE",
        bin_code="bin-line",
        scan1_event_id=104,
        scan1_visit_key="line-visit-1",
        created_at=NOW,
        updated_at=NOW,
    )
    face = FaceWork(
        id="face-1",
        owner_domain="smt_auto",
        work_line_id=12,
        scope_id=scope,
        purpose="SUPPLY",
        plan_revision=1,
        change_id="change-1",
        rack_id="rack-1",
        rack_face="A",
        rack_job_id="rack-job-1",
        preparation_action_id="rack-action-1",
        demand_state="ACTIVE",
        phase="WAIT_RACK",
        feed_operation_id="feed-operation-1",
        feed_message_id=1,
        window_id="window-1",
        window_kind="SEGMENT",
        return_operation_id="return-operation-1",
        return_message_id=2,
        consumed_outcome_revision=1,
        review_reason="MANUAL_REVIEW",
        created_at=NOW,
        updated_at=NOW,
    )
    returned = BinReturn(
        id="return-1",
        owner_domain="smt_auto",
        work_line_id=12,
        scope_id=scope,
        bin_code="bin-1",
        scan3_event_id=102,
        scan3_visit_key="visit-3",
        first_scan4_event_id=103,
        first_scan4_received_at=NOW,
        fifo_visit_key="fifo-1",
        consumed_outcome_revision=1,
        return_state="OBSERVED",
        is_current=True,
        close_reason="RETURNED",
        closed_at=NOW,
        created_at=NOW,
        updated_at=NOW,
    )
    line_state = WorklineState(
        owner_domain="smt_auto",
        work_line_id=12,
        line_run_id=scope,
        revision=3,
        updated_at=NOW,
        drain_phase="REQUESTED",
        drain_operation_id="drain-operation-1",
        drain_message_id=3,
        candidate_cursor=0,
    )

    command = EcsCommand(
        command_code="BIN_ARM_CMD_1",
        id=uuid7(),
        owner_domain="smt_auto",
        call_key="call-1",
        call_key_digest="digest-1",
        input_raw=WIRE,
        request_wire=WIRE,
        request_sha256=sha256(WIRE).hexdigest(),
        device_code="BIN-ARM-1",
        task_type="PICK_AND_PUT",
        route={},
        target="bin-arm",
        delivery_snapshot={},
        expires_at=NOW,
        created_at=NOW,
        status="DONE",
        delivery_status="DONE",
        blocked=False,
        needs_reconciliation=False,
    )
    scan2_event = CallbackReceipt(
        receipt_id=101,
        id=uuid7(),
        operation="ecs.event",
        operation_id="scan2-operation-1",
        protocol="ecs-event",
        owner_domain="smt_auto",
        device_code="BIN-ARM-1",
        active=False,
        raw_digest=sha256(WIRE).hexdigest(),
        compare_mode="RAW",
        status_code=200,
        resp_timestamp=1,
        created_at=NOW,
        event_envelope={"event_type": "SCAN2"},
    )
    scan3_event = CallbackReceipt(
        receipt_id=102,
        id=uuid7(),
        operation="ecs.event",
        operation_id="scan3-operation-1",
        protocol="ecs-event",
        owner_domain="smt_auto",
        device_code="BIN-ARM-1",
        active=False,
        raw_digest=sha256(WIRE).hexdigest(),
        compare_mode="RAW",
        status_code=200,
        resp_timestamp=1,
        created_at=NOW,
        event_envelope={"event_type": "SCAN3"},
    )
    scan4_event = CallbackReceipt(
        receipt_id=103,
        id=uuid7(),
        operation="ecs.event",
        operation_id="scan4-operation-1",
        protocol="ecs-event",
        owner_domain="smt_auto",
        device_code="BIN-ARM-1",
        active=False,
        raw_digest=sha256(WIRE).hexdigest(),
        compare_mode="RAW",
        status_code=200,
        resp_timestamp=1,
        created_at=NOW,
        event_envelope={"event_type": "SCAN4"},
    )
    transport_receipts = [
        CallbackReceipt(
            receipt_id=receipt_id,
            id=uuid7(),
            operation=operation,
            operation_id=f"{operation}-id",
            protocol="wms-transport",
            owner_domain="smt_auto",
            active=False,
            raw_digest=sha256(WIRE).hexdigest(),
            compare_mode="RAW",
            status_code=200,
            resp_timestamp=1,
            created_at=NOW,
        )
        for receipt_id, operation in (
            (801, "transport.result"),
            (802, "transport.applied"),
            (803, "transport.position"),
        )
    ]
    event = CallbackReceipt(
        receipt_id=701,
        id=uuid7(),
        operation="ecs.event",
        operation_id="event-operation-1",
        protocol="ecs-event",
        owner_domain="smt_auto",
        device_code="BIN-ARM-1",
        active=False,
        raw_digest=sha256(WIRE).hexdigest(),
        compare_mode="RAW",
        status_code=200,
        resp_timestamp=1,
        created_at=NOW,
        event_envelope={"event_type": "SCAN2"},
        event_context={"bin_code": "bin-1"},
    )
    send = EcsSendEvidence(
        command_code=command.command_code,
        lease_id="lease-ecs-1",
        attempt_revision=1,
        outcome="ACKNOWLEDGED",
        occurred_at=NOW,
        http_status=200,
    )
    result = EcsResultEvidence(
        command_code=command.command_code,
        semantic_digest="semantic-1",
        effective_payload={"result": {"state": "SUCCESS"}},
        applied=True,
        http_status=200,
        response_wire=WIRE,
        response_sha256=sha256(WIRE).hexdigest(),
        occurred_at=NOW,
        receipt_id=701,
    )
    ecs_exchange = EcsHttpExchange(
        id=uuid7(),
        command_code=command.command_code,
        device_code="BIN-ARM-1",
        interaction_kind="COMMAND",
        **_http_fields(),
    )

    wms_receipt = CallbackReceipt(
        receipt_id=702,
        id=uuid7(),
        operation="sorting.task.completion_confirm@v1",
        operation_id="wms-operation-1",
        protocol="wms-callback",
        owner_domain="smt_auto",
        active=False,
        raw_digest=sha256(WIRE).hexdigest(),
        compare_mode="RAW",
        status_code=200,
        resp_timestamp=1,
        created_at=NOW,
        application_ref={"kind": "sorting-task"},
        diagnostic=[{"code": "RETAINED"}],
    )
    wms_exchange = WmsHttpExchange(
        id=uuid7(),
        operation_id=uuid7(),
        operation="sorting.task.completion_confirm@v1",
        interaction_kind="DECISION",
        **_http_fields(),
    )

    db.add_all(
        [
            task,
            job,
            action,
            message,
            attempt,
            transport_exchange,
            result_exchange,
            position_exchange,
            *transport_receipts,
            passage,
            line_passage,
            face,
            returned,
            line_state,
            command,
            scan2_event,
            scan3_event,
            scan4_event,
            event,
            send,
            result,
            ecs_exchange,
            wms_receipt,
            wms_exchange,
        ]
    )
    await db.flush()
    wms_exchange.message_id = message.id
    wms_exchange.lease_id = attempt.lease_id
    await db.commit()
    return {
        "transport_id": transport_id,
        "scope": scope,
        "operation_id": operation_id,
        "command_code": command.command_code,
    }


async def test_four_query_capabilities_read_real_facts_without_cross_domain_inference(db):
    ids = await _seed_four_domains(db)

    transport_page = await transport.list_transports(db, _params(limit=10))
    assert transport_page["items"][0]["rack_lifecycle_type"] == "ENTRY"
    transport_detail = await transport.get_transport(db, ids["transport_id"])
    assert transport_detail["rack_lifecycle"]["dispatch_action_id"] == "rack-action-1"
    assert transport_detail["rack_lifecycle"]["rack_id"] == "rack-1"
    assert transport_detail["rack_lifecycle"]["source"] == {
        "kind": "RACK_POSITION",
        "location_code": "KT11",
    }
    assert "do-not-return" not in str(transport_detail)
    transport_history = await transport.history(db, ids["transport_id"], _params(limit=10))
    assert {item["source"]["kind"] for item in transport_history["items"]} >= {
        "TRANSPORT_TASK",
        "TRANSPORT_HTTP_EXCHANGE",
        "CALLBACK_RECEIPT",
    }
    assert {item["event_type"] for item in transport_history["items"]} >= {
        "SUBMISSION_ACCEPTANCE_RECORDED",
        "RESULT_CALLBACK_RECEIVED",
        "POSITION_CALLBACK_RECEIVED",
        "OUTCOME_RECORDED",
        "OUTCOME_APPLIED",
        "POSITION_OBSERVATION_RECORDED",
    }

    bin_page = await bin_roller.list_scopes(db, _params(owner_domain="smt_auto", workline_id="12"))
    assert {item["fact_type"] for item in bin_page["items"]} == {
        "BIN_PASSAGE",
        "FACE_WORK",
        "BIN_RETURN",
    }
    bin_detail = await bin_roller.get_scope(
        db,
        ids["scope"],
        _params(owner_domain="smt_auto", workline_id="12"),
    )
    task_facts = await sorting_task._bin_roller_facts(
        db,
        SimpleNamespace(task_id=ids["scope"], owner_domain="smt_auto", work_line_id=12),
    )
    assert task_facts.related_count == 3
    assert {item["fact_type"] for item in bin_detail["facts"]} == {
        "BIN_PASSAGE",
        "FACE_WORK",
        "BIN_RETURN",
    }
    current = await bin_roller.current_workline(db, 12, "smt_auto")
    assert current["workline_state"]["fact_type"] == "WORKLINE_STATE"
    bin_history = await bin_roller.history(
        db,
        ids["scope"],
        _params(owner_domain="smt_auto", workline_id="12", limit=100),
    )
    history_event_types = {item["event_type"] for item in bin_history["items"]}
    assert history_event_types >= {
        "PASSAGE_SCAN2_RECORDED",
        "PASSAGE_CLOSED",
        "FACE_WORK_REGISTERED",
        "RETURN_SCAN3_RECORDED",
        "RETURN_SCAN4_FIFO_ANCHORED",
        "BIN_RETURN_CLOSED",
    }
    assert history_event_types.isdisjoint(
        {
            "PASSAGE_DIRECTION_COMMAND_RECORDED",
            "PASSAGE_RESULT_CONSUMED",
            "FACE_RACK_PREPARATION_LINKED",
            "FACE_FEED_REQUEST_RECORDED",
            "FACE_RETURN_REQUEST_RECORDED",
            "FACE_PHASE_OBSERVED",
            "FACE_WINDOW_OBSERVED",
            "FACE_OUTCOME_CONSUMED",
            "FACE_REVIEW_RECORDED",
            "RETURN_STATE_OBSERVED",
            "RETURN_OUTCOME_CONSUMED",
            "WORKLINE_STATE_OBSERVED",
            "WORKLINE_DRAIN_REQUEST_RECORDED",
            "WORKLINE_DRAIN_PHASE_OBSERVED",
            "WORKLINE_DRAIN_CURSOR_OBSERVED",
        }
    )

    device_page = await device_interaction.list_interactions(
        db, _params(owner_domain="smt_auto", device_code="BIN-ARM-1")
    )
    assert {item["fact_type"] for item in device_page["items"]} == {
        "EVENT",
        "COMMAND",
        "SEND_EVIDENCE",
        "RESULT_EVIDENCE",
        "HTTP_EXCHANGE",
    }
    assert all(
        not {"request_wire", "response_wire", "input_raw"}.intersection(item)
        for item in device_page["items"]
    )
    assert all("do-not-return" not in str(item) for item in device_page["items"])

    wms_page = await wms_interaction.list_interactions(db, _params(owner_domain="smt_auto"))
    assert {item["fact_type"] for item in wms_page["items"]} == {
        "REQUEST",
        "DELIVERY_ATTEMPT",
        "HTTP_EXCHANGE",
        "CALLBACK_RECEIPT",
        "APPLICATION",
    }
    assert any(
        item["active"] is False
        for item in wms_page["items"]
        if item["fact_type"] == "CALLBACK_RECEIPT"
    )
    assert all("do-not-return" not in str(item) for item in wms_page["items"])

    history = await wms_interaction.operation_history(
        db, "wms-operation-1", _params(owner_domain="smt_auto")
    )
    assert history["items"]
    assert all(item["time_basis"] for item in history["items"])
