from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.carton.validate@v1", Endpoint.DECISIONS)
class CartonValidate(RequestPayload):
    task_id: Nonempty
    carton_id: Nonempty
    expected_cover_type: Nonempty
    barcode: Nonempty
