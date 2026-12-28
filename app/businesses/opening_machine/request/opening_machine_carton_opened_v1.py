"""Opt-in full-carton outbound fact, independent of material transfer."""

from typing import Literal

from pydantic import Field

from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.carton.opened@v1", Endpoint.FACTS)
class CartonOpened(RequestPayload):
    task_id: Nonempty
    product_code: Nonempty
    carton_id: Nonempty
    cover_type: Literal["UPPER", "LOWER"]
    command_code: Nonempty
    outbound_qty: int = Field(strict=True, gt=0, le=2**63 - 1)
