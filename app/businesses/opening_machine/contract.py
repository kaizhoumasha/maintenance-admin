"""Deployment confirmations for extensions that v1.19 does not guarantee."""

from pydantic import BaseModel, ConfigDict, Field


class LineContract(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")

    completion_device: str = Field(min_length=1)
    pcs_per_board: int = Field(ge=1, le=2000)
    exception_notify: bool = False
    report_carton_opened: bool = False
