"""SMT-AUTO business models over the shared sorting execution ledgers."""

from sqlalchemy.orm import Mapped, relationship

from app.businesses._components.sorting_task.ledger_models import (
    SortingTaskInput,
    SortingTaskRequest,
)
from app.businesses._components.sorting_task.material_models import (
    AutoInboundDecisionRound,
    AutoInboundPlate,
    AutoInboundSourceMember,
    AutoOutboundDecisionRound,
    AutoOutboundPlate,
    AutoOutboundSourceMember,
    AutoSupplyMember,
    SortingBin,
    SortingDecisionRound,
    SortingMaterial,
    SortingRack,
)
from app.businesses._components.sorting_task.models import SortingTaskRecord


class AutoTask(SortingTaskRecord):
    __mapper_args__ = {"polymorphic_identity": "AUTO"}

    inputs: Mapped[list[SortingTaskInput]] = relationship(SortingTaskInput, overlaps="task")
    requests: Mapped[list[SortingTaskRequest]] = relationship(SortingTaskRequest, overlaps="task")


# Stable AUTO names.  The mapped classes and tables are owned by the shared
# sorting_task component, so MANUAL and AUTO use one execution ledger.
AutoTaskInput = SortingTaskInput
AutoTaskRequest = SortingTaskRequest
AutoBinWork = SortingBin

TABLES = {
    "task": AutoTask.__table__,
    "input": AutoTaskInput.__table__,
    "request": AutoTaskRequest.__table__,
    "rack": SortingRack.__table__,
    "bin_work": AutoBinWork.__table__,
    "decision_round": SortingDecisionRound.__table__,
    "material": SortingMaterial.__table__,
}

__all__ = [
    "AutoBinWork",
    "AutoInboundDecisionRound",
    "AutoInboundPlate",
    "AutoInboundSourceMember",
    "AutoOutboundDecisionRound",
    "AutoOutboundPlate",
    "AutoOutboundSourceMember",
    "AutoSupplyMember",
    "AutoTask",
    "AutoTaskInput",
    "AutoTaskRequest",
    "SortingDecisionRound",
    "SortingMaterial",
    "SortingRack",
    "TABLES",
]
