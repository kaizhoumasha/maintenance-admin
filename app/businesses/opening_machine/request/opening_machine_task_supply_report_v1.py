from pydantic import ConfigDict

from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, SupplyCounts, register


class CoverTotals(SupplyCounts):
    model_config = ConfigDict(extra="forbid")


@register("opening_machine.task.supply_report@v1", Endpoint.FACTS)
class TaskSupplyReport(RequestPayload):
    task_id: Nonempty
    product_code: Nonempty
    execution_target_sets: int
    upper: CoverTotals
    lower: CoverTotals
