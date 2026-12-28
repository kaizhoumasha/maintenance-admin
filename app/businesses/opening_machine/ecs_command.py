"""Opening-machine ECS commands from the reviewed device contract."""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from app.integrations.ecs_command import ecs_command
from app.integrations.ecs_command.contracts import ErrorDetail

MAX_LOAD_PCS = 2000


class OpeningResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")


class CartonLoadResult(OpeningResult):
    actual_qty: Annotated[int, Field(strict=True, ge=0)] | None = None


class TaskCompletedResult(OpeningResult):
    """Completion acknowledgement from ECS/Buffer.

    The default preserves the pre-contract empty SUCCESS result while the
    frozen contract allows a real peer to state the handoff fact explicitly.
    """

    ready_for_next_task: bool = True


class OpeningLocation(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    location_id: Annotated[str, Field(min_length=1)]
    location_type: Annotated[str, Field(min_length=1)]


class PickSource(OpeningLocation):
    bin_type: Annotated[str, Field(min_length=1)]
    cover_type: Annotated[str, Field(pattern="^(UPPER|LOWER)$")]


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

    start_operation_id: Annotated[str, Field(min_length=1)]
    source: PickSource
    target: OpeningLocation


class _CartonCommandFields(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    task_id: Annotated[str, Field(min_length=1)]
    carton_id: Annotated[str, Field(min_length=1)]
    product_code: Annotated[str, Field(min_length=1)]
    cover_type: Annotated[str, Field(pattern="^(UPPER|LOWER)$")]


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
class OpenCarton(_CartonCommandFields):
    max_get_layers: Annotated[int, Field(strict=True, ge=1, le=1000)]
    source_command_code: Annotated[str, Field(min_length=1)]


@ecs_command(
    "CARTON_LOAD_REQUEST",
    device_roles=("ARM02",),
    annex_id="opening_machine.carton_load_request",
    annex_version="1",
    result=CartonLoadResult,
    error=ErrorDetail,
    timeout_min_ms=1,
    timeout_max_ms=60000,
)
class CartonLoadRequest(_CartonCommandFields):
    planned_qty: Annotated[int, Field(strict=True, ge=1, le=MAX_LOAD_PCS)]
    max_get_layers: Annotated[int, Field(strict=True, ge=1, le=1000)]
    source_command_code: Annotated[str, Field(min_length=1)]

    def as_open_carton(self) -> OpenCarton:
        """Return the compatible OPEN_CARTON payload for ECS versions without a load verb."""
        return OpenCarton(**self.model_dump(exclude={"planned_qty"}))


@ecs_command(
    "MOVE_BACKWARD",
    device_roles=("REMAINING_BUFFER",),
    annex_id="opening_machine.move_backward",
    annex_version="1",
    result=OpeningResult,
    error=ErrorDetail,
    timeout_min_ms=1,
    timeout_max_ms=60000,
)
class MoveBackward(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    source: OpeningLocation


@ecs_command(
    "TASK_COMPLETED",
    device_roles=("REMAINING_BUFFER", "COMPLETION"),
    annex_id="opening_machine.task_completed",
    annex_version="1",
    result=TaskCompletedResult,
    error=ErrorDetail,
    timeout_min_ms=1,
    timeout_max_ms=60000,
)
class TaskCompleted(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    task_id: Annotated[str, Field(min_length=1)]
    product_code: Annotated[str, Field(min_length=1)]
    notice_operation_id: Annotated[str, Field(min_length=1)]
