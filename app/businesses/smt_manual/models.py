"""SMT-MANUAL views over the shared sorting execution ledgers."""

from app.businesses._components.sorting_task.ledger_models import (
    SortingTaskInput,
    SortingTaskRequest,
)
from app.businesses._components.sorting_task.material_models import SortingBin, SortingRack
from app.businesses._components.sorting_task.models import SortingTaskRecord


class ManualTask(SortingTaskRecord):
    __mapper_args__ = {"polymorphic_identity": "MANUAL"}


BIN_COMPLETION_OPERATION = "manual_bin.work_completed@v1"
RACK_COMPLETION_OPERATIONS = (
    "manual_rack.direct_pick_completed@v1",
    "outbound.return_rack.task_completed@v1",
)


# MANUAL uses the shared sorting ledgers. These aliases keep the business module
# focused on its SCAN2 material flow without introducing a second rack model.
ManualInput = SortingTaskInput
ManualRequest = SortingTaskRequest
TaskMember = SortingRack
ManualBin = SortingBin

TABLES = {
    "task": ManualTask.__table__,
    "input": ManualInput.__table__,
    "member": TaskMember.__table__,
    "manual_bin": ManualBin.__table__,
    "request": ManualRequest.__table__,
}
