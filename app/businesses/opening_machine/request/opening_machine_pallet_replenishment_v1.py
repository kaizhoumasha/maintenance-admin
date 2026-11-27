from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.pallet.replenishment@v1", Endpoint.DECISIONS)
class PalletReplenishment(RequestPayload):
    task_id: Nonempty
    workline_code: Nonempty
    carton_id: Nonempty
    location: Nonempty
