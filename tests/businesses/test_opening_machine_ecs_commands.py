import pytest
from pydantic import ValidationError

from app.businesses.opening_machine.ecs_command import (
    OpenCarton,
    OpeningLocation,
    PickAndPut,
    PickLayerQuota,
)


def test_opening_machine_ecs_commands_validate_contract_fields():
    assert PickAndPut(
        carton_id="U001",
        cover_type="UPPER",
        start_operation_id="op-1",
        source=OpeningLocation(location_id="STATION_A", location_type="BIN"),
        target=OpeningLocation(location_id="STATION_INPUT01", location_type="BIN"),
    ).model_dump() == {
        "carton_id": "U001",
        "cover_type": "UPPER",
        "start_operation_id": "op-1",
        "source": {"location_id": "STATION_A", "location_type": "BIN"},
        "target": {"location_id": "STATION_INPUT01", "location_type": "BIN"},
    }
    assert OpenCarton(carton_id="U001", source_command_code="cmd-1")
    assert PickLayerQuota(carton_id="U001", max_layers=11, source_command_code="cmd-1")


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
        (OpenCarton, {"carton_id": "", "source_command_code": "cmd-1"}),
        (PickLayerQuota, {"carton_id": "U001", "max_layers": 0, "source_command_code": "cmd-1"}),
    ],
)
def test_opening_machine_ecs_commands_reject_invalid_fields(model, data):
    with pytest.raises(ValidationError):
        model(**data)
