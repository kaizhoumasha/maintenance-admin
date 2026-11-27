from app.businesses.opening_machine.mock_wms import (
    CARTON_SUPPLY_REPORT,
    CARTON_VALIDATE,
    DISCREPANCY,
    SUPPLY_REPORT,
    TASK_STARTED,
    OpeningMachineWmsMock,
)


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
            "execution_target_sets": 6,
        },
    }
    assert mock.receive(message) == (200, "RECORDED", {})
    assert mock.receive(message) == (200, "DUPLICATE", {})


def test_mock_wms_validates_carton_and_rejects_conflicting_replay():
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
                    "execution_target_sets": 6,
                },
            }
        )[0]
        == 200
    )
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
    changed = {**message, "data": {**message["data"], "expected_cover_type": "LOWER"}}
    assert mock.receive(changed) == (409, "CONFLICT", {"reason_code": "IDEMPOTENCY_CONFLICT"})


def test_mock_wms_can_update_or_cancel_queued_tasks():
    mock = OpeningMachineWmsMock("OPEN-LINE-01", "548")
    mock.issue_task(operation_id="issued", task_id="OPEN-002", requested_sets=5)
    changed = mock.update_task(operation_id="updated", task_id="OPEN-002", requested_sets=7)
    assert changed["data"]["task_version"] == 2
    cancelled = mock.cancel_task(operation_id="cancelled", task_id="OPEN-002")
    assert cancelled["data"] == {"task_id": "OPEN-002"}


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
            "execution_target_sets": 6,
        },
    }
    assert mock.receive(start)[0] == 200
    supply = {
        "operation_id": "supply",
        "operation": SUPPLY_REPORT,
        "data": {
            "task_id": "OPEN-003",
            "product_code": "548",
            "execution_target_sets": 6,
            "upper": {"drawn_pcs": 8, "success_pcs": 6, "ng_pcs": 2},
            "lower": {"drawn_pcs": 6, "success_pcs": 6, "ng_pcs": 0},
        },
    }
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
                    "execution_target_sets": 6,
                },
            }
        )[0]
        == 200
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
