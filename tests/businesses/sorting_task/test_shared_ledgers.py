"""The sorting component owns the common task/rack/bin ledgers."""

from app.businesses._components.sorting_task.ledger_models import (
    SortingTaskInput,
    SortingTaskRequest,
)
from app.businesses._components.sorting_task.material_models import SortingBin, SortingRack
from app.businesses.smt_auto.models import AutoBinWork, AutoTaskInput, AutoTaskRequest
from app.businesses.smt_manual.models import ManualBin, ManualInput, ManualRequest, TaskMember


def test_auto_and_manual_use_the_same_shared_mappings():
    assert AutoTaskInput is SortingTaskInput
    assert ManualInput is SortingTaskInput
    assert AutoTaskRequest is SortingTaskRequest
    assert ManualRequest is SortingTaskRequest
    assert AutoBinWork is SortingBin
    assert ManualBin is SortingBin
    assert TaskMember is SortingRack


def test_shared_component_declares_all_sorting_ledgers():
    from app.businesses._components.sorting_task.composition import COMPONENT

    assert COMPONENT.model_modules == (
        "app.businesses._components.sorting_task.models",
        "app.businesses._components.sorting_task.ledger_models",
        "app.businesses._components.sorting_task.material_models",
    )
