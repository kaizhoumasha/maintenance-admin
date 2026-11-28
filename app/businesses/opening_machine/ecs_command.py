"""Opening-machine ECS commands from the reviewed device contract."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.integrations.ecs_command import ecs_command
from app.integrations.ecs_command.contracts import ErrorDetail


class OpeningResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class OpeningLocation(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    location_id: Annotated[str, Field(min_length=1)]
    location_type: Annotated[str, Field(min_length=1)]


@ecs_command(
    "PICK_AND_PUT",
    device_roles=("ARM01",),
    annex_id="opening_machine.pick_and_put",
    annex_version="1",
    result=OpeningResult,
    error=ErrorDetail,
    timeout_min_ms=1,
    timeout_max_ms=60000,
)
class PickAndPut(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    carton_id: Annotated[str, Field(min_length=1)]
    cover_type: Annotated[str, Field(pattern="^(UPPER|LOWER)$")]
    start_operation_id: Annotated[str, Field(min_length=1)]
    source: OpeningLocation
    target: OpeningLocation


@ecs_command(
    "OPEN_CARTON",
    device_roles=("ARM02",),
    annex_id="opening_machine.open_carton",
    annex_version="1",
    result=OpeningResult,
    error=ErrorDetail,
    timeout_min_ms=1,
    timeout_max_ms=60000,
)
class OpenCarton(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    carton_id: Annotated[str, Field(min_length=1)]
    source_command_code: Annotated[str, Field(min_length=1)]


@ecs_command(
    "PICK_LAYER_QUOTA",
    device_roles=("ARM03",),
    annex_id="opening_machine.pick_layer_quota",
    annex_version="1",
    result=OpeningResult,
    error=ErrorDetail,
    timeout_min_ms=1,
    timeout_max_ms=60000,
)
class PickLayerQuota(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    carton_id: Annotated[str, Field(min_length=1)]
    max_layers: Annotated[int, Field(strict=True, ge=1, le=1000)]
    source_command_code: Annotated[str, Field(min_length=1)]
