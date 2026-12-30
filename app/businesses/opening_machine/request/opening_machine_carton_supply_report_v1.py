from typing import Annotated

from pydantic import Field

from app.integrations.wms_request import Endpoint

from ._common import Nonempty, SupplyCounts, register


@register("opening_machine.carton.supply_report@v1", Endpoint.FACTS)
class CartonSupplyReport(SupplyCounts):
    task_id: Nonempty
    product_code: Nonempty
    carton_id: Nonempty
    cover_type: Annotated[str, Field(pattern="^(UPPER|LOWER)$")]
