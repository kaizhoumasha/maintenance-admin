import pytest

from app.businesses.opening_machine.mock_wms import (
    CARTON_OPENED,
    CARTON_SUPPLY_REPORT,
    CARTON_VALIDATE,
    DISCREPANCY,
    SUPPLY_REPORT,
    TASK_COMPLETED,
    TASK_STARTED,
    TASK_SUBMIT,
    OpeningMachineWmsMock,
)


def test_mock_wms_accepts_a_formal_start_without_preconfigured_line_or_product():
    mock = OpeningMachineWmsMock()
    message = {
        "operation_id": "started-dynamic",
        "operation": TASK_STARTED,
        "data": {
            "task_id": "TASK-DYNAMIC-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "task_version": 7,
            "execution_target_sets": 30,
        },
    }

    assert mock.receive(message) == (200, "RECORDED", {})
    task = mock.task_status("TASK-DYNAMIC-001")
    assert (task["workline_code"], task["product_code"]) == ("OPEN-LINE-01", "548")
    assert task["execution_target_sets"] == 30


def test_mock_wms_uses_the_received_product_for_a_second_task():
    mock = OpeningMachineWmsMock()
    started = {
        "operation_id": "started-dynamic-2",
        "operation": TASK_STARTED,
        "data": {
            "task_id": "TASK-DYNAMIC-002",
            "workline_code": "LINE-B",
            "product_code": "PRODUCT-B",
            "task_version": 1,
            "execution_target_sets": 2,
        },
    }

    assert mock.receive(started) == (200, "RECORDED", {})
    validate = {
        "operation_id": "validate-dynamic-2",
        "operation": CARTON_VALIDATE,
        "data": {
            "task_id": "TASK-DYNAMIC-002",
            "carton_id": "B-001",
            "barcode": "B-001-RAW",
            "expected_cover_type": "UPPER",
        },
    }
    status, code, data = mock.receive(validate)
    assert (status, code) == (200, "DECIDED")
    assert data["product_code"] == "PRODUCT-B"
    assert data["material_code"] == "UPPER-PRODUCT-B"


def test_mock_wms_can_stage_a_task_with_context_from_the_submit_wire():
    mock = OpeningMachineWmsMock()

    envelope, change = mock.prepare(
        "submit",
        "TASK-DYNAMIC-003",
        "submit-dynamic-3",
        1,
        workline_code="LINE-C",
        product_code="PRODUCT-C",
        upper_qty=4,
        lower_qty=3,
    )

    assert envelope["data"]["workline_code"] == "LINE-C"
    assert envelope["data"]["product_code"] == "PRODUCT-C"
    mock.finish_delivery(envelope, change, 200)
    assert mock.task_status("TASK-DYNAMIC-003")["product_code"] == "PRODUCT-C"


def test_mock_wms_issues_and_confirms_start_once():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-001", requested_sets=5)

    message = {
        "operation_id": "started",
        "operation": TASK_STARTED,
        "data": {
            "task_id": "OPEN-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "task_version": 1,
            "execution_target_sets": 5,
        },
    }
    assert mock.receive(message) == (200, "RECORDED", {})
    assert mock.receive(message) == (200, "DUPLICATE", {})


@pytest.fixture
def started_mock():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-VALIDATE", requested_sets=5)
    assert (
        mock.receive(
            {
                "operation_id": "started",
                "operation": TASK_STARTED,
                "data": {
                    "task_id": "OPEN-VALIDATE",
                    "workline_code": "OPEN-LINE-01",
                    "product_code": "548",
                    "task_version": 1,
                    "execution_target_sets": 5,
                },
            }
        )[0]
        == 200
    )
    return mock


@pytest.mark.parametrize(
    ("barcode", "cover", "qty"),
    [
        (
            "P151-1531-000.AHF,Q16,M151-1531-000.ACC-04031-01-GP3,D,L2642,SCMC00120261013000019",
            "UPPER",
            16,
        ),
        (
            "P151-1238-000.FHF,Q22,M151-1238-000.FCC-04032-01-GP3,D,L2609,SCMC00120260225000312",
            "LOWER",
            22,
        ),
        ("P151-1531-000.AHF,Q7,M1,D,L2,S3", "UPPER", 7),
        ("P151-1238-000.FHF,Q22,M1", "UPPER", None),
        ("P151-1531-000.AHF,Q16,M1", "LOWER", None),
        ("P151-0000-000.AHF,Q16,M1", "UPPER", None),
        ("P151-1531-000.AHF,M1", "UPPER", None),
        ("P151-1531-000.AHF,Q0,M1", "UPPER", None),
        ("P151-1531-000.AHF,Q16x,M1", "UPPER", None),
        ("P151-1531-000.AHF,Q16,Q22", "UPPER", None),
    ],
)
def test_mock_carton_uses_label_part_and_quantity(started_mock, barcode, cover, qty):
    message = dict(
        operation_id="label",
        operation=CARTON_VALIDATE,
        data=dict(
            task_id="OPEN-VALIDATE", carton_id=barcode, barcode=barcode, expected_cover_type=cover
        ),
    )
    status, code, data = started_mock.receive(message)
    assert (status, code) == (200, "DECIDED")
    assert started_mock.receive(message) == (status, code, data)
    if qty is None:
        assert data["decision"] == "REJECT"
    else:
        assert data["decision"] == "ALLOW"
        assert data["cover_type"] == cover
        assert data["available_pcs"] == qty
        assert data["carton_id"] == barcode


def test_mock_wms_validates_carton_and_rejects_conflicting_replay(started_mock):
    mock = started_mock
    message = {
        "operation_id": "validate",
        "operation": CARTON_VALIDATE,
        "data": {
            "task_id": "OPEN-VALIDATE",
            "carton_id": "U001",
            "expected_cover_type": "UPPER",
            "barcode": "U001-RAW",
        },
    }
    status, code, data = mock.receive(message)
    assert (status, code) == (200, "DECIDED")
    assert data["available_pcs"] == 22
    assert mock.receive(message) == (status, code, data)
    changed = {**message, "data": {**message["data"], "expected_cover_type": "LOWER"}}
    assert mock.receive(changed) == (409, "CONFLICT", {"reason_code": "IDEMPOTENCY_CONFLICT"})


def test_mock_wms_can_update_or_cancel_queued_tasks():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-002", requested_sets=5)
    changed = mock.update_task(operation_id="updated", task_id="OPEN-002", requested_sets=7)
    assert changed["data"]["task_version"] == 2
    cancelled = mock.cancel_task(operation_id="cancelled", task_id="OPEN-002")
    assert cancelled["data"] == {"task_id": "OPEN-002"}


def test_mock_wms_preserves_independent_upper_and_lower_targets():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    issued = mock.issue_task(
        operation_id="issued-qty",
        task_id="OPEN-QTY-001",
        upper_qty=10,
        lower_qty=6,
    )
    assert issued["data"]["requested_sets"] == 10
    assert issued["data"]["upper_qty"] == 10
    assert issued["data"]["lower_qty"] == 6

    updated = mock.update_task(
        operation_id="updated-qty",
        task_id="OPEN-QTY-001",
        upper_qty=12,
        lower_qty=8,
    )
    assert updated["data"]["task_version"] == 2
    assert updated["data"]["requested_sets"] == 12
    assert updated["data"]["upper_qty"] == 12
    assert updated["data"]["lower_qty"] == 8


def test_mock_wms_submits_the_spec_operation_with_upper_and_lower_targets():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    submitted = mock.submit_task(
        operation_id="submit-qty",
        task_id="OPEN-SUBMIT-001",
        upper_qty=10,
        lower_qty=6,
    )
    assert submitted["operation"] == TASK_SUBMIT
    assert submitted["data"]["upper_qty"] == 10
    assert submitted["data"]["lower_qty"] == 6


def test_outbound_requires_opening_and_counts_the_full_carton_once():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued-planned", task_id="OPEN-PLANNED-001", requested_sets=5)
    mock.receive(
        {
            "operation_id": "started-planned",
            "operation": TASK_STARTED,
            "data": {
                "task_id": "OPEN-PLANNED-001",
                "workline_code": "OPEN-LINE-01",
                "product_code": "548",
                "task_version": 1,
                "execution_target_sets": 5,
            },
        }
    )
    status, code, data = mock.receive(
        {
            "operation_id": "validate-planned",
            "operation": CARTON_VALIDATE,
            "data": {
                "task_id": "OPEN-PLANNED-001",
                "carton_id": "U-PLANNED",
                "expected_cover_type": "UPPER",
                "barcode": "U-PLANNED-RAW",
                "planned_qty": 7,
            },
        }
    )
    assert (status, code) == (200, "DECIDED")
    assert data["available_pcs"] == 22
    assert "outbound_qty" not in data
    assert not mock.task_status("OPEN-PLANNED-001")["outbound_cartons"]
    fact = dict(
        task_id="OPEN-PLANNED-001",
        product_code="548",
        carton_id="U-PLANNED",
        command_code="OPEN-1",
        cover_type="UPPER",
        outbound_qty=22,
    )
    message = dict(operation_id="opened", operation=CARTON_OPENED, data=fact)
    assert (
        mock.receive(dict(message, operation_id="partial", data=dict(fact, outbound_qty=7)))[0]
        == 409
    )
    assert mock.receive(message) == (200, "RECORDED", {})
    assert mock.receive(message) == (200, "DUPLICATE", {})
    assert mock.receive(dict(message, operation_id="other"))[0] == 409
    assert mock.task_status("OPEN-PLANNED-001")["outbound_cartons"] == {
        "U-PLANNED": dict(fact, operation_id="opened")
    }


def test_mock_wms_spec_lifecycle_submit_start_supply_complete():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    submitted = mock.submit_task(
        operation_id="e2e-submit",
        task_id="OPEN-E2E-001",
        upper_qty=10,
        lower_qty=6,
    )
    assert submitted["operation"] == TASK_SUBMIT

    started = {
        "operation_id": "e2e-start",
        "operation": TASK_STARTED,
        "data": {
            "task_id": "OPEN-E2E-001",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "task_version": 1,
            "execution_target_sets": 10,
        },
    }
    assert mock.receive(started) == (200, "RECORDED", {})
    supply = {
        "operation_id": "e2e-supply",
        "operation": SUPPLY_REPORT,
        "data": {
            "task_id": "OPEN-E2E-001",
            "product_code": "548",
            "execution_target_sets": 10,
            "upper": {"drawn_pcs": 10, "success_pcs": 10, "ng_pcs": 0},
            "lower": {"drawn_pcs": 6, "success_pcs": 6, "ng_pcs": 0},
        },
    }
    assert mock.receive(supply) == (200, "RECORDED", {})
    completed = mock.complete_task(
        operation_id="e2e-complete",
        task_id="OPEN-E2E-001",
        supply_report_operation_id="e2e-supply",
    )
    assert completed["operation"] == TASK_COMPLETED
    assert completed["data"]["supply_report_operation_id"] == "e2e-supply"


def test_mock_wms_deduplicates_supply_and_discrepancy_reports():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-003", requested_sets=5)
    start = {
        "operation_id": "started",
        "operation": TASK_STARTED,
        "data": {
            "task_id": "OPEN-003",
            "workline_code": "OPEN-LINE-01",
            "product_code": "548",
            "task_version": 1,
            "execution_target_sets": 5,
        },
    }
    assert mock.receive(start)[0] == 200
    supply = {
        "operation_id": "supply",
        "operation": SUPPLY_REPORT,
        "data": {
            "task_id": "OPEN-003",
            "product_code": "548",
            "execution_target_sets": 5,
            "upper": {"drawn_pcs": 8, "success_pcs": 6, "ng_pcs": 2},
            "lower": {"drawn_pcs": 6, "success_pcs": 6, "ng_pcs": 0},
        },
    }
    assert mock.receive(supply)[0] == 409
    supply["operation_id"] = "corrected-supply"
    supply["data"]["upper"] = {"drawn_pcs": 5, "success_pcs": 3, "ng_pcs": 2}
    supply["data"]["lower"] = {"drawn_pcs": 5, "success_pcs": 5, "ng_pcs": 0}
    assert mock.receive(supply) == (200, "RECORDED", {})
    assert mock.receive(supply) == (200, "DUPLICATE", {})
    discrepancy = {
        "operation_id": "difference",
        "operation": DISCREPANCY,
        "data": {
            "task_id": "OPEN-003",
            "carton_id": "U001",
            "expected_remaining_pcs": 0,
            "observed_remaining_pcs": 2,
        },
    }
    assert mock.receive(discrepancy) == (200, "RECORDED", {})
    assert mock.receive(discrepancy) == (200, "DUPLICATE", {})


def test_mock_wms_replays_the_same_completion_notification():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-004", requested_sets=5)
    assert (
        mock.receive(
            {
                "operation_id": "started",
                "operation": TASK_STARTED,
                "data": {
                    "task_id": "OPEN-004",
                    "workline_code": "OPEN-LINE-01",
                    "product_code": "548",
                    "task_version": 1,
                    "execution_target_sets": 5,
                },
            }
        )[0]
        == 200
    )
    mock.receive(
        {
            "operation_id": "supply-004",
            "operation": SUPPLY_REPORT,
            "data": {
                "task_id": "OPEN-004",
                "product_code": "548",
                "execution_target_sets": 5,
                "upper": {"drawn_pcs": 5, "success_pcs": 5, "ng_pcs": 0},
                "lower": {"drawn_pcs": 5, "success_pcs": 5, "ng_pcs": 0},
            },
        }
    )
    first = mock.complete_task(
        operation_id="completed", task_id="OPEN-004", supply_report_operation_id="supply-004"
    )
    replay = mock.complete_task(
        operation_id="completed", task_id="OPEN-004", supply_report_operation_id="supply-004"
    )
    assert replay == first


def test_mock_wms_deduplicates_per_carton_supply_accounting():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-005", requested_sets=5)
    report = {
        "operation_id": "carton-report",
        "operation": CARTON_SUPPLY_REPORT,
        "data": {
            "task_id": "OPEN-005",
            "product_code": "548",
            "carton_id": "U001",
            "cover_type": "UPPER",
            "drawn_pcs": 8,
            "success_pcs": 6,
            "ng_pcs": 2,
        },
    }
    assert mock.receive(report) == (200, "RECORDED", {})
    assert mock.receive(report) == (200, "DUPLICATE", {})
    changed = {**report, "data": {**report["data"], "drawn_pcs": 6}}
    assert mock.receive(changed) == (409, "CONFLICT", {"reason_code": "IDEMPOTENCY_CONFLICT"})


def test_mock_wms_rejects_carton_accounting_without_carton_id():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-006", requested_sets=5)
    report = {
        "operation_id": "carton-report",
        "operation": CARTON_SUPPLY_REPORT,
        "data": {
            "task_id": "OPEN-006",
            "product_code": "548",
            "cover_type": "UPPER",
            "drawn_pcs": 8,
            "success_pcs": 6,
            "ng_pcs": 2,
        },
    }
    assert mock.receive(report) == (422, "REJECTED", {"reason_code": "INVALID_DATA"})


def test_mock_wms_rejects_unknown_carton_task_and_invalid_message_identity():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    carton = {
        "operation_id": "unknown-carton",
        "operation": CARTON_VALIDATE,
        "data": {"task_id": "MISSING", "expected_cover_type": "UPPER", "barcode": "U001"},
    }
    assert mock.receive(carton)[2]["decision"] == "REJECT"
    assert mock.receive({"operation_id": "", "operation": CARTON_VALIDATE, "data": {}}) == (
        422,
        "REJECTED",
        {"reason_code": "INVALID_DATA"},
    )
    assert mock.receive(
        {"operation_id": "bad-json", "operation": CARTON_VALIDATE, "data": {"bad": {1, 2}}}
    ) == (422, "REJECTED", {"reason_code": "INVALID_DATA"})


def test_operator_retries_unconfirmed_submit_with_original_identity():
    import pytest

    mock = OpeningMachineWmsMock("OPEN-MOCK-01", "548")
    quantities = dict(upper_qty=5, lower_qty=3)
    original, change = mock.prepare("submit", "T", "first", 100, **quantities)
    mock.finish_delivery(original, change, 503)
    with pytest.raises(KeyError):
        mock.task_status("T")
    with pytest.raises(ValueError):
        mock.prepare("submit", "T", "other", 150, upper_qty=6, lower_qty=3)
    replay, change = mock.prepare("submit", "T", "second", 200, **quantities)
    assert replay == original
    mock.finish_delivery(replay, change, 200)
    assert mock.task_status("T")["upper_qty"] == 5
