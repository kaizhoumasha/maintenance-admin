from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.station.event_report@v1", Endpoint.FACTS)
class StationEventReport(RequestPayload):
    workline_code: Nonempty
    event_type: Nonempty
    location: Nonempty
    occurred_at: int
