from sqlalchemy import select

from .models import OpeningTask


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
                task.pending = False
            return len(tasks)


def build_service(capabilities):
    return OpeningMachineService(capabilities)
