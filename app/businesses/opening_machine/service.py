from sqlalchemy import select

from app.core.identifiers import uuid7

from .models import OpeningTask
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
                if task.state != "QUEUED":
                    task.pending = False
                    continue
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
