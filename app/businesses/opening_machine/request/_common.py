from typing import Annotated

from pydantic import Field, model_validator

from app.integrations.wms_request import Endpoint, RequestPayload, request_operation

Nonempty = Annotated[str, Field(min_length=1)]


def register(name: str, endpoint: Endpoint):
    return request_operation(name, endpoint)


class SupplyCounts(RequestPayload):
    drawn_pcs: Annotated[int, Field(strict=True, ge=0)]
    success_pcs: Annotated[int, Field(strict=True, ge=0)]
    ng_pcs: Annotated[int, Field(strict=True, ge=0)]

    @model_validator(mode="after")
    def validate_totals(self):
        if self.drawn_pcs != self.success_pcs + self.ng_pcs:
            raise ValueError("drawn_pcs must equal success_pcs + ng_pcs")
        return self
