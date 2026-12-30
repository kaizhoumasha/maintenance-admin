import pytest
from pydantic import ValidationError

from app.businesses.opening_machine.ecs_command import (
    MoveBackward,
    OpenCarton,
    OpeningLocation,
    PickAndPut,
)
from scripts.opening_ecs_mock import Outcome


def test_opening_machine_ecs_commands_validate_contract_fields():
    pick = {
        "start_operation_id": "op-1",
        "source": {
            "location_id": "STATION_A",
            "location_type": "BIN",
            "bin_type": "548",
            "cover_type": "UPPER",
        },
        "target": {"location_id": "STATION_INPUT01", "location_type": "BIN"},
    }
    assert PickAndPut.model_validate(pick).model_dump(mode="json") == pick
    assert OpenCarton(
        task_id="OPEN-001",
        carton_id="U001",
        product_code="548",
        cover_type="UPPER",
        max_get_layers=3,
        source_command_code="cmd-1",
    )
    assert MoveBackward(
        source=OpeningLocation(location_id="OP-BUFFER01", location_type="WORK_PLATFORM"),
    ).model_dump() == {
        "source": {"location_id": "OP-BUFFER01", "location_type": "WORK_PLATFORM"},
    }


def test_opening_ecs_mock_result_can_carry_frozen_contract_data():
    outcome = Outcome.model_validate(
        {"result": "SUCCESS", "data": {"actual_qty": 5, "ready_for_next_task": False}}
    )
    assert outcome.data == {"actual_qty": 5, "ready_for_next_task": False}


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
                "source": {"location_id": "", "location_type": "WORK_PLATFORM"},
            },
        ),
    ],
)
def test_opening_machine_ecs_commands_reject_invalid_fields(model, data):
    with pytest.raises(ValidationError):
        model(**data)
