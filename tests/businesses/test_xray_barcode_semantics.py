from app.businesses.xray.event_data import ArrivalData, CountData, ScanData

BASE = {
    "event_id": "e8b902a0-18c6-4ec5-9715-2a2d237393d4",
    "reel_id": "b8fc8936-8c1f-44e4-8196-4b570d0a904d",
}


def test_entry_scan_uses_old_barcode():
    event = ScanData.model_validate(
        BASE
        | {
            "scan_stage": "ENTRY",
            "scan_status": "OK",
            "old_barcode": "OLD-1",
            "template_id": "CUSTOM-TEMPLATE",
        }
    )

    assert event.old_barcode == "OLD-1"
    assert not hasattr(event, "barcode") or event.barcode is None


def test_verify_scan_requires_old_and_new_barcodes():
    event = ScanData.model_validate(
        BASE
        | {
            "scan_stage": "VERIFY",
            "scan_status": "OK",
            "old_barcode": "OLD-1",
            "new_barcode": "NEW-1",
        }
    )

    assert event.old_barcode == "OLD-1"
    assert event.new_barcode == "NEW-1"


def test_count_event_uses_old_barcode():
    event = CountData.model_validate(
        BASE
        | {
            "old_barcode": "OLD-1",
            "template_id": "CUSTOM-TEMPLATE",
            "count_status": "OK",
            "qty": 1,
        }
    )

    assert event.old_barcode == "OLD-1"


def test_counted_arrival_uses_old_and_new_barcodes():
    event = ArrivalData.model_validate(
        BASE
        | {
            "old_barcode": "OLD-1",
            "new_barcode": "NEW-1",
            "mode": "COUNTED",
            "ready_for_pick": True,
        }
    )

    assert event.old_barcode == "OLD-1"
    assert event.new_barcode == "NEW-1"
