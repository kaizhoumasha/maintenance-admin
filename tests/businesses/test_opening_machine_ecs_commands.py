import pytest
from pydantic import ValidationError

from app.businesses.opening_machine.ecs_command import (
    CartonLoadRequest,
    MoveBackward,
    OpenCarton,
    OpeningLocation,
    PickAndPut,
)
from app.integrations.ecs_command import compile_commands


def test_opening_machine_ecs_commands_validate_contract_fields():
    assert PickAndPut(
        cover_type="UPPER",
        start_operation_id="op-1",
        source=OpeningLocation(location_id="STATION_A", location_type="BIN"),
        target=OpeningLocation(location_id="STATION_INPUT01", location_type="BIN"),
    ).model_dump() == {
        "cover_type": "UPPER",
        "start_operation_id": "op-1",
        "source": {"location_id": "STATION_A", "location_type": "BIN"},
        "target": {"location_id": "STATION_INPUT01", "location_type": "BIN"},
    }
    assert OpenCarton(
        task_id="OPEN-001",
        carton_id="U001",
        product_code="548",
        cover_type="UPPER",
        max_get_layers=3,
        source_command_code="cmd-1",
    )
    assert MoveBackward(
        carton_id="U001",
        source=OpeningLocation(location_id="OP-BUFFER01", location_type="WORK_PLATFORM"),
    ).model_dump() == {
        "carton_id": "U001",
        "source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"},
    }
    assert CartonLoadRequest(
        task_id="OPEN-001",
        carton_id="U001",
        product_code="548",
        cover_type="UPPER",
        planned_qty=5,
        max_get_layers=3,
        source_command_code="cmd-1",
    ).as_open_carton().model_dump() == {
        "task_id": "OPEN-001",
        "carton_id": "U001",
        "product_code": "548",
        "cover_type": "UPPER",
        "max_get_layers": 3,
        "source_command_code": "cmd-1",
    }


def test_open_carton_legacy_fallback_is_accepted_by_the_registered_ecs_contract():
    load_request = CartonLoadRequest(
        task_id="OPEN-LEGACY-001",
        carton_id="U001",
        product_code="548",
        cover_type="UPPER",
        planned_qty=5,
        max_get_layers=3,
        source_command_code="pick-1",
    )
    legacy_payload = load_request.as_open_carton()
    bindings, annexes = compile_commands(OpenCarton, CartonLoadRequest)

    assert {binding.task_type for binding in bindings} == {
        "OPEN_CARTON",
        "CARTON_LOAD_REQUEST",
    }
    assert legacy_payload.model_dump() == {
        "task_id": "OPEN-LEGACY-001",
        "carton_id": "U001",
        "product_code": "548",
        "cover_type": "UPPER",
        "max_get_layers": 3,
        "source_command_code": "pick-1",
    }
    assert OpenCarton.model_validate(legacy_payload.model_dump()) == legacy_payload
    assert ("opening_machine.open_carton", "1") in {(key[0], key[1]) for key in annexes}


@pytest.mark.parametrize(
    "model, data",
    [
        (
            PickAndPut,
            {
                "carton_id": "U001",
                "cover_type": "SIDE",
                "start_operation_id": "op-1",
                "source": {"location_id": "A", "location_type": "BIN"},
                "target": {"location_id": "B", "location_type": "BIN"},
            },
        ),
        (
            OpenCarton,
            {
                "task_id": "OPEN-001",
                "carton_id": "",
                "product_code": "548",
                "cover_type": "UPPER",
                "max_get_layers": 3,
                "source_command_code": "cmd-1",
            },
        ),
        (
            MoveBackward,
            {
                "carton_id": "",
                "source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"},
            },
        ),
        (
            CartonLoadRequest,
            {
                "task_id": "OPEN-001",
                "carton_id": "U001",
                "product_code": "548",
                "cover_type": "UPPER",
                "planned_qty": 0,
                "max_get_layers": 1,
                "source_command_code": "cmd-1",
            },
        ),
    ],
)
def test_opening_machine_ecs_commands_reject_invalid_fields(model, data):
    with pytest.raises(ValidationError):
        model(**data)
