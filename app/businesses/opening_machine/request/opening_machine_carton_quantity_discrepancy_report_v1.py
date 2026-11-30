from typing import Annotated

from pydantic import Field

from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.carton.quantity_discrepancy_report@v1", Endpoint.FACTS)
class CartonQuantityDiscrepancyReport(RequestPayload):
    task_id: Nonempty
    carton_id: Nonempty
    expected_remaining_pcs: Annotated[int, Field(strict=True, ge=0)]
    observed_remaining_pcs: Annotated[int, Field(strict=True, ge=0)]
