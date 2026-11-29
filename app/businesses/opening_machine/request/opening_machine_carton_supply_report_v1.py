from typing import Annotated

from pydantic import Field, model_validator

from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.carton.supply_report@v1", Endpoint.FACTS)
class CartonSupplyReport(RequestPayload):
    task_id: Nonempty
    product_code: Nonempty
    carton_id: Nonempty
    cover_type: Annotated[str, Field(pattern="^(UPPER|LOWER)$")]
    drawn_pcs: Annotated[int, Field(strict=True, ge=0)]
    success_pcs: Annotated[int, Field(strict=True, ge=0)]
    ng_pcs: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def validate_totals(self):
        if self.drawn_pcs != self.success_pcs + self.ng_pcs:
            raise ValueError("drawn_pcs must equal success_pcs + ng_pcs")
        return self
