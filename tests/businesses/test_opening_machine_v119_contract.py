"""Opening-machine ECS v1.19 command contract baseline."""

import pytest
from pydantic import ValidationError

from app.businesses.opening_machine import composition
from app.businesses.opening_machine.ecs_command import (
    MoveBackward,
    OpenCarton,
    PickAndPut,
    TaskCompleted,
)
from app.integrations.ecs_command import compile_commands
from scripts.seed_data import (
    INTEGRATION_DEVICE_ROUTES,
    INTEGRATION_DEVICES,
    INTEGRATION_WORKLINE_POSITIONS,
    INTEGRATION_WORKLINES,
)

EXPECTED_COMMANDS = {"PICK_AND_PUT", "OPEN_CARTON", "MOVE_BACKWARD", "TASK_COMPLETED"}
EXPECTED_SEED_DEVICES = {
    "OP-ARM01": "ARM01",
    "OP-ARM02": "ARM02",
    "OP-STATION_INPUT01": "INPUT_STATION",
    "OP-STATION_NGBUFFER1": "NG_BUFFER",
    "OP-STATION_SCAN1": "SCAN_STATION",
    "OP-BUFFER_BEFORE_WORK": "BUFFER_BEFORE_WORK",
    "OP-WORK01": "WORK",
    "OP-BUFFER01": "REMAINING_BUFFER",
}


def test_v119_command_payloads_accept_confirmed_fields_and_ignore_extensions():
    pick = PickAndPut.model_validate(
        {
            "start_operation_id": "operation-1",
            "source": {
                "location_id": "STATION_A",
                "location_type": "BIN",
                "bin_type": "548",
                "cover_type": "UPPER",
                "bin_id": "BIN-01",
            },
            "target": {"location_id": "STATION_INPUT01", "location_type": "BIN"},
            "supplier_extension": "ignored",
        }
    )
    assert pick.source.cover_type == "UPPER"

    open_carton = OpenCarton.model_validate(
        {
            "task_id": "OPEN-001",
            "carton_id": "U001",
            "product_code": "548",
            "cover_type": "UPPER",
            "max_get_layers": 3,
            "source_command_code": "CMD-ARM01-001",
            "supplier_extension": "ignored",
        }
    )
    assert open_carton.max_get_layers == 3
    assert open_carton.source_command_code == "CMD-ARM01-001"

    move_backward = MoveBackward.model_validate(
        {
            "source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"},
            "supplier_extension": "ignored",
        }
    )
    assert move_backward.source.location_id == "OP-BUFFER01"

    completed = TaskCompleted.model_validate(
        {
            "task_id": "OPEN-001",
            "product_code": "548",
            "notice_operation_id": "operation-2",
            "supplier_extension": "ignored",
        }
    )
    assert completed.notice_operation_id == "operation-2"


def test_v119_open_carton_requires_max_get_layers_and_source_command_code():
    payload = {
        "task_id": "OPEN-001",
        "carton_id": "U001",
        "product_code": "548",
        "cover_type": "UPPER",
    }
    with pytest.raises(ValidationError):
        OpenCarton.model_validate(payload)
    with pytest.raises(ValidationError):
        OpenCarton.model_validate({**payload, "max_get_layers": 3})
    with pytest.raises(ValidationError):
        OpenCarton.model_validate({**payload, "source_command_code": "cmd-1"})


def test_v119_formal_annexes_include_only_the_four_confirmed_command_contracts():
    bindings, annexes = compile_commands(*composition.COMMANDS)
    assert {binding.task_type for binding in bindings} == EXPECTED_COMMANDS
    assert {key[0] for key in annexes} == {
        "opening_machine.pick_and_put",
        "opening_machine.open_carton",
        "opening_machine.move_backward",
        "opening_machine.task_completed",
    }


def test_v119_formal_command_registry_has_no_legacy_carton_load_request():
    assert {command.__name__ for command in composition.COMMANDS} == {
        "PickAndPut",
        "OpenCarton",
        "MoveBackward",
        "TaskCompleted",
    }


def test_v119_legacy_command_is_history_only():
    assert tuple(command.__name__ for command in composition.HISTORY_COMMANDS) == (
        "CartonLoadRequest",
    )
    assert all(command.__name__ != "CartonLoadRequest" for command in composition.COMMANDS)


def test_v119_seed_devices_routes_and_positions_match_confirmed_status_contract():
    line = next(item for item in INTEGRATION_WORKLINES if item["line_code"] == "OPEN-LINE-01")
    devices = {
        item["device_code"]: item
        for item in INTEGRATION_DEVICES
        if item["work_line_id"] == line["id"]
    }
    routes = {item["device_code"]: item for item in INTEGRATION_DEVICE_ROUTES}
    positions = {
        item["position_code"]: item
        for item in INTEGRATION_WORKLINE_POSITIONS
        if item["work_line_id"] == line["id"]
    }

    assert set(EXPECTED_SEED_DEVICES) <= set(devices)
    assert all(
        line["device_bindings"].get(role) == device_code
        for device_code, role in EXPECTED_SEED_DEVICES.items()
    )
    assert all(routes[code]["ecs_origin"] == "http://10.24.209.31:8080" for code in devices)
    assert line["position_bindings"]["CARTON_INLET"] == "STATION_INPUT01"
    assert line["position_bindings"]["CARTON_SCAN"] == "OP-STATION_SCAN1"
    assert set(line["position_bindings"].values()) <= set(positions)
    assert {
        "STATION_A",
        "STATION_B",
        "STATION_INPUT01",
        "OP-STATION_SCAN1",
        "OP-WORK01",
        "OP-BUFFER01",
        "OP-STATION_NGBUFFER1",
    } <= set(positions)
    assert all(item["work_line_id"] == line["id"] for item in positions.values())


def test_line_contract_only_requires_completion_device_and_board_size():
    from app.businesses.opening_machine.contract import LineContract

    contract = LineContract(completion_device="OP-BUFFER01", pcs_per_board=2)
    assert not contract.exception_notify
    assert LineContract(
        completion_device="OP-BUFFER01", pcs_per_board=2, exception_notify=True
    ).exception_notify


def test_opening_service_uses_workline_binding_without_signing_config(monkeypatch):
    from types import SimpleNamespace

    import app.core

    monkeypatch.setattr(
        app.core,
        "get_settings",
        lambda: SimpleNamespace(
            OPENING_ECS_LINES={},
        ),
    )

    service = composition.build_service(SimpleNamespace())

    assert not hasattr(service, "signed_devices")


@pytest.mark.parametrize("side", ["upper", "lower"])
@pytest.mark.parametrize(
    "change",
    [
        {"drawn_pcs": "5"},
        {"ng_pcs": False},
        {"success_pcs": 4.0},
        {"success_pcs": 6, "ng_pcs": -1},
        {"success_pcs": 5},
        {"extra": 1},
        {},
    ],
)
def test_supply_report_validates_both_sides(side, change):
    counts = dict(drawn_pcs=5, success_pcs=4, ng_pcs=1)
    data = dict(
        task_id="T", product_code="548", execution_target_sets=5, upper=counts, lower=counts
    )
    data[side] = counts | change if change else {}
    with pytest.raises(ValidationError):
        composition.TaskSupplyReport.model_validate(data)
