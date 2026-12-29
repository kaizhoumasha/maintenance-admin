import pytest
from pydantic import ValidationError

from app.businesses.coarse_sorting.ecs_command import MoveForwardResult
from app.businesses.coarse_sorting.request.inbound_coarse_sorting_validate_bind_v1 import (
    ValidateBind,
)
from app.businesses.smt_auto.ecs_event.scan_completed import PlatformScan
from app.businesses.smt_auto.request.outbound_material_movement_report_v1 import MovementReport
from app.businesses.xray.contracts import DECISIONS
from app.integrations.ecs_callback.envelope import EcsEventEnvelope
from app.integrations.ecs_command.contracts import ResultEnvelope
from app.integrations.wms_callback.operation import CallbackPayload
from app.integrations.wms_transport.callback.payloads import Resulted


def test_ecs_event_accepts_peer_added_envelope_and_payload_fields():
    envelope = EcsEventEnvelope.model_validate(
        {
            "device_code": "PLATFORM_SCANNER-1",
            "event_type": "SCAN_COMPLETED",
            "timestamp": 1,
            "peer_envelope_field": "ignored",
            "data": {
                "location": "SCAN_PLATFORM",
                "barcode": "REEL-1",
                "previous_command_code": "CMD-1",
                "thickness_mm": 20,
                "peer_payload_field": {"trace": "ignored"},
            },
        }
    )
    payload = PlatformScan.model_validate(envelope.data)
    assert payload.barcode == "REEL-1"
    assert payload.thickness_mm == 20
    assert "peer_envelope_field" not in envelope.model_dump()
    assert "peer_payload_field" not in payload.model_dump()


def test_ecs_command_result_accepts_peer_added_envelope_and_result_fields():
    envelope = ResultEnvelope.model_validate(
        {
            "command_code": "MOVE_FORWARD-1",
            "device_code": "CONVEYOR-1",
            "result": "SUCCESS",
            "finish_time": 1,
            "peer_envelope_field": True,
            "data": {"actual_qty": 1, "peer_result_field": {"trace": "ignored"}},
        }
    )
    result = MoveForwardResult.model_validate(envelope.data)
    assert result.actual_qty == 1
    assert "peer_envelope_field" not in envelope.model_dump()
    assert "peer_result_field" not in result.model_dump()


def test_wms_callback_accepts_peer_added_top_level_and_nested_fields():
    class Nested(CallbackPayload):
        value: str

    class Payload(CallbackPayload):
        nested: Nested

    payload = Payload.model_validate(
        {
            "nested": {"value": "accepted", "peer_nested_field": "ignored"},
            "peer_payload_field": "ignored",
        }
    )
    assert payload.nested.value == "accepted"
    assert "peer_payload_field" not in payload.model_dump()
    assert "peer_nested_field" not in payload.nested.model_dump()


def test_wms_decision_accepts_peer_added_top_level_and_nested_fields():
    decision = DECISIONS["COUNT"].validate_python(
        {
            "result": "OK",
            "label_variables": {
                "ID": "ID-1",
                "PHHPN": "PN",
                "SPKG": "PKG",
                "MMfrPN": "MFR",
                "VVendor": "VENDOR",
                "QQTYPC": "QTY",
                "Location": "LOC",
                "DDC": "DDC",
                "DateTime": "2026-12-11T00:00:00Z",
                "LLC": "LLC",
                "peer_nested_field": "ignored",
            },
            "peer_decision_field": {"trace": "ignored"},
        }
    )
    assert decision.result == "OK"
    assert "peer_decision_field" not in decision.model_dump()
    assert "peer_nested_field" not in decision.label_variables.model_dump()


def test_wms_fact_accepts_peer_added_top_level_and_nested_fields():
    payload = MovementReport.model_validate(
        {
            "task_id": "TASK-1",
            "source_locator": {
                "type": "BIN_CELL",
                "bin_code": "BIN-1",
                "cell_id": "CELL-1",
                "peer_nested_field": "ignored",
            },
            "barcode": "REEL-1",
            "to_locator": {
                "type": "RACK_SLOT",
                "rack_id": "RACK-1",
                "rack_face": "A",
                "slot_id": "SLOT-1",
            },
            "occurred_at": 1,
            "peer_fact_field": "ignored",
        }
    )
    assert payload.task_id == "TASK-1"
    assert "peer_fact_field" not in payload.model_dump()
    assert "peer_nested_field" not in payload.source_locator.model_dump()


def test_wms_transport_result_accepts_peer_added_top_level_and_nested_fields():
    payload = Resulted.model_validate(
        {
            "transport_task_id": "transport-1",
            "kind": "RACK_MOVE",
            "outcome_revision": 1,
            "rack_id": "RACK-1",
            "status": "SUCCEEDED",
            "final_position": {
                "kind": "RACK_POSITION",
                "location_code": "CTU01",
                "peer_nested_field": {"trace": "ignored"},
            },
            "peer_transport_field": True,
        }
    )
    assert payload.transport_task_id == "transport-1"
    assert "peer_transport_field" not in payload.model_dump()
    assert "peer_nested_field" not in payload.final_position.model_dump()


def test_callback_payload_default_is_explicitly_peer_tolerant():
    class Payload(CallbackPayload):
        value: int

    parsed = Payload.model_validate({"value": 1, "peer_field": {"trace": "ignored"}})
    assert parsed.value == 1
    assert parsed.model_dump() == {"value": 1}


def test_wms_decision_request_keeps_required_fields_strict():
    with pytest.raises(ValidationError):
        ValidateBind.model_validate({"workline_code": "LINE", "peer_field": "ignored"})
