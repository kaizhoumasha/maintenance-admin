from app.integrations.wms_request import Endpoint, RequestPayload

from ._common import Nonempty, register


@register("opening_machine.task.started@v1", Endpoint.FACTS)
class TaskStarted(RequestPayload):
    task_id: Nonempty
    workline_code: Nonempty
    product_code: Nonempty
    task_version: int
    execution_target_sets: int
    started_at: int
