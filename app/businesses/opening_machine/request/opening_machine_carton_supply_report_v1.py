from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.carton.supply_report@v1", Endpoint.FACTS)
class CartonSupplyReport(RequestPayload):
    task_id: Nonempty
    product_code: Nonempty
    carton_id: Nonempty
    cover_type: Nonempty
    drawn_pcs: int
    success_pcs: int
    ng_pcs: int
