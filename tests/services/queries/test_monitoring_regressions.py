from types import SimpleNamespace

import pytest

from app.core.errors import AppError
from app.schemas.monitoring import MonitoringParams
from app.services.queries import bin_roller, device_interaction, wms_interaction


def test_invalid_bin_workline_id_is_an_invalid_request():
    with pytest.raises(AppError):
        bin_roller._workline_id(MonitoringParams(workline_id="abc"))


def test_device_evidence_inherits_command_identity():
    command = SimpleNamespace(owner_domain="smt_auto", device_code="D1")
    send = SimpleNamespace(
        command_code="C1",
        lease_id="L1",
        attempt_revision=1,
        outcome="ACK",
        occurred_at=None,
        observation_id=None,
        http_status=None,
        response_wire=None,
        late=False,
    )
    result = SimpleNamespace(
        command_code="C1",
        semantic_digest="digest",
        effective_payload={},
        applied=False,
        http_status=200,
        response_sha256="hash",
        attempt_id=None,
        receipt_id=None,
        occurred_at=None,
    )

    assert device_interaction._send(send, command)["device_code"] == "D1"
    assert device_interaction._send(send, command)["owner_domain"] == "smt_auto"
    assert device_interaction._result(result, command)["device_code"] == "D1"
    assert device_interaction._result(result, command)["owner_domain"] == "smt_auto"


def test_wms_request_and_attempt_preserve_scope_identity():
    message = SimpleNamespace(
        id=1,
        target="wms",
        protocol="wms-transport",
        operation="transport.task.submit@v1",
        operation_id="operation-1",
        business_key="transport-1",
        scope_owner="smt_auto",
        scope_kind="TASK",
        scope_id="task-1",
        exchange_id="exchange-1",
        request_record_id="request-1",
        delivery_snapshot=None,
        frozen_request_sha256=None,
        frozen_request_wire=None,
        status="PENDING",
        delivery_uncertain=False,
        pause_reason=None,
        fail_reason=None,
        replacement_blocked=False,
        attempts=0,
        not_received_count=0,
        dispatch_attempt_count=0,
        last_attempt_at=None,
        dispatch_started_at=None,
        terminal_response_at=None,
        last_response_record_id=None,
        terminal_response_record_id=None,
        superseded_by_message_id=None,
        created_at=None,
        updated_at=None,
        expires_at=None,
    )
    attempt = SimpleNamespace(
        id="attempt-1",
        message_id=1,
        lease_id="lease-1",
        exchange_id="exchange-1",
        request_record_id="request-1",
        protocol="wms-transport",
        operation=message.operation,
        operation_id=message.operation_id,
        business_key="transport-1",
        started_at=None,
        response_observed_at=None,
        response_completed_at=None,
        finished_at=None,
        attempt_state="OPEN",
        response_state=None,
        response_verdict=None,
        failure_kind=None,
        close_reason=None,
        response_http_status=None,
        response_record_id=None,
        response_wire=None,
        late=False,
        revision=1,
    )

    request = wms_interaction._request(message)
    delivery = wms_interaction._attempt(attempt, message)
    assert request["owner_domain"] == "smt_auto"
    assert request["transport_task_id"] == "transport-1"
    assert delivery["owner_domain"] == "smt_auto"
    assert delivery["transport_task_id"] == "transport-1"
