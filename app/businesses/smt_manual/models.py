"""SMT-MANUAL views over the shared sorting-task execution ledgers."""

from app.businesses._components.sorting_task.models import SortingTaskRecord
from app.businesses.smt_auto.models import AutoBinWork, AutoTaskInput, AutoTaskRequest, SortingRack


class ManualTask(SortingTaskRecord):
    __mapper_args__ = {"polymorphic_identity": "MANUAL"}


BIN_COMPLETION_OPERATION = "manual_bin.work_completed@v1"
RACK_COMPLETION_OPERATIONS = (
    "manual_rack.direct_pick_completed@v1",
    "outbound.return_rack.task_completed@v1",
)


# The shared tables retain the original MANUAL column names alongside the AUTO
# ledger columns. Keeping these aliases preserves existing service contracts.
ManualInput = AutoTaskInput
ManualRequest = AutoTaskRequest
TaskMember = SortingRack
ManualBin = AutoBinWork

TABLES = {
    "task": ManualTask.__table__,
    "input": ManualInput.__table__,
    "member": TaskMember.__table__,
    "manual_bin": ManualBin.__table__,
    "request": ManualRequest.__table__,
}
