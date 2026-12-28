"""Deployment confirmations for extensions that v1.19 does not guarantee."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LineContract(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    # The only supported extension is a distinct load command. OPEN_CARTON
    # must not trigger a second board delivery on these lines.
    load_contract: Literal["OPEN_ONLY_THEN_LOAD_RESULT_AFTER_TRANSFER"]
    completion_device: str = Field(min_length=1)
    pcs_per_board: int = Field(ge=1, le=2000)
    exception_notify: bool = False
    report_carton_opened: bool = False
