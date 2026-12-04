import pytest
from pydantic import ValidationError

from app.businesses.xray.contracts import LabelVariables
from app.businesses.xray.ecs_command import LegacyCountDecision
from app.businesses.xray.event_data import CountData, ScanData
from app.businesses.xray.request.inbound_xray_count_decide_v1 import CountDecide


def scan_data(**overrides):
    payload = {
        "event_id": "e8b902a0-18c6-4ec5-9715-2a2d237393d4",
        "reel_id": "b8fc8936-8c1f-44e4-8196-4b570d0a904d",
        "scan_stage": "ENTRY",
        "scan_status": "OK",
        "old_barcode": "PKG-OLD-A",
        "template_id": "CUSTOM-TEMPLATE",
    }
    payload.update(overrides)
    return payload


def label_variables(**overrides):
    payload = {
        "ID": "CUSTOM-TEMPLATE",
        "PHHPN": "part",
        "SPKG": "new-label",
        "MMfrPN": "mpn",
        "VVendor": "vendor",
        "QQTYPC": "0",
        "Location": "",
        "DDC": "2623",
        "DateTime": "2026-12-04 09:48:34",
        "LLC": "lot",
    }
    payload.update(overrides)
    return payload


def test_scan_data_accepts_custom_template_and_redundant_fields():
    model = ScanData.model_validate(scan_data(extra_device_field="ignored"))

    assert model.template_id == "CUSTOM-TEMPLATE"
    assert not hasattr(model, "extra_device_field")


def test_label_variables_accepts_custom_id_and_optional_qr_code():
    model = LabelVariables.model_validate(label_variables(QrCode="qr-content"))

    assert model.ID == "CUSTOM-TEMPLATE"
    assert model.QrCode == "qr-content"
    without_qr_code = LabelVariables.model_validate(label_variables())
    assert without_qr_code.QrCode is None
    assert "QrCode" not in without_qr_code.model_dump()


def test_label_variables_rejects_empty_qr_code():
    with pytest.raises(ValidationError):
        LabelVariables.model_validate(label_variables(QrCode=""))


def test_qr_code_is_serialized_in_the_ecs_label_command():
    command = LegacyCountDecision(
        reel_id="b8fc8936-8c1f-44e4-8196-4b570d0a904d",
        source_event_id="e8b902a0-18c6-4ec5-9715-2a2d237393d4",
        decision="OK",
        label={"variables": label_variables(QrCode="qr-content")},
    )

    assert command.model_dump(mode="json")["label"]["variables"]["QrCode"] == "qr-content"


def test_count_data_accepts_custom_template():
    model = CountData.model_validate(
        {
            "event_id": "e8b902a0-18c6-4ec5-9715-2a2d237393d4",
            "reel_id": "b8fc8936-8c1f-44e4-8196-4b570d0a904d",
            "old_barcode": "PKG-OLD-A",
            "template_id": "CUSTOM-TEMPLATE",
            "count_status": "OK",
            "qty": 1,
        }
    )

    assert model.template_id == "CUSTOM-TEMPLATE"


def test_count_decide_accepts_the_same_custom_template():
    model = CountDecide(
        workline_code="XRAY-LINE-01",
        barcode="PKG-OLD-A",
        actual_qty=1,
        template_id="CUSTOM-TEMPLATE",
        observed_at=1,
    )

    assert model.template_id == "CUSTOM-TEMPLATE"
