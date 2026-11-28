from sqlalchemy import select

from app.core.identifiers import uuid7

from .models import OpeningCarton, OpeningTask
from .request.opening_machine_task_started_v1 import TaskStarted


class OpeningMachineService:
    """Placeholder service until the independent business tables are designed."""

    def __init__(self, capabilities):
        self.capabilities = capabilities

    async def scan_pending(self, *, limit: int = 100) -> int:
        if type(limit) is not int or limit < 1:
            raise ValueError("limit must be a positive integer")
        async with self.capabilities.session_factory() as session, session.begin():
            tasks = list(
                (
                    await session.scalars(
                        select(OpeningTask)
                        .where(OpeningTask.pending.is_(True))
                        .order_by(OpeningTask.id)
                        .limit(limit)
                    )
                ).all()
            )
            for task in tasks:
                if task.state == "STARTING":
                    result = await self.capabilities.wms.get_result(
                        session,
                        message_id=task.started_message_id,
                        operation="opening_machine.task.started@v1",
                        operation_id=task.started_operation_id,
                    )
                    if result.response_code == "RECORDED" and result.delivery_status == "DONE":
                        task.state = "STARTED"
                    else:
                        task.pending = True
                        continue
                if task.state != "STARTED":
                    task.pending = False
                    continue
                target = task.execution_target_sets or task.requested_sets
                cartons = list(
                    (
                        await session.scalars(
                            select(OpeningCarton)
                            .where(
                                OpeningCarton.product_code == task.product_code,
                                OpeningCarton.state == "AVAILABLE",
                                OpeningCarton.available_pcs >= target,
                            )
                            .order_by(OpeningCarton.carton_id)
                            .with_for_update()
                        )
                    ).all()
                )
                by_cover = {carton.cover_type: carton for carton in cartons}
                if "UPPER" not in by_cover or "LOWER" not in by_cover:
                    task.pending = True
                    continue
                upper, lower = by_cover["UPPER"], by_cover["LOWER"]
                upper.state = lower.state = "RESERVED"
                upper.task_id = lower.task_id = task.task_id
                task.upper_carton_id = upper.carton_id
                task.lower_carton_id = lower.carton_id
                task.pending = False
                continue
            queued = [task for task in tasks if task.state == "QUEUED"]
            for task in queued:
                task.execution_target_sets = task.requested_sets + task.requested_sets % 2
                operation_id = str(uuid7())
                result = await self.capabilities.wms.send(
                    session,
                    TaskStarted(
                        task_id=task.task_id,
                        workline_code=task.workline_code,
                        product_code=task.product_code,
                        task_version=task.task_version,
                        execution_target_sets=task.execution_target_sets,
                        started_at=int(self.capabilities.wms.clock().timestamp() * 1000),
                    ),
                    operation_id=operation_id,
                )
                task.started_operation_id = operation_id
                task.started_message_id = result.message_id
                task.state = "STARTING"
                task.pending = False
            return len(tasks)


def build_service(capabilities):
    return OpeningMachineService(capabilities)
