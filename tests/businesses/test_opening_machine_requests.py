import pytest
from pydantic import ValidationError

from app.businesses.opening_machine.request import (
    opening_machine_carton_quantity_discrepancy_report_v1 as discrepancy,
)
from app.businesses.opening_machine.request.opening_machine_carton_supply_report_v1 import (
    CartonSupplyReport,
)


def test_carton_supply_report_requires_strict_balanced_counts_and_cover_type():
    payload = CartonSupplyReport(
        task_id="task-1",
        product_code="548",
        carton_id="carton-1",
        cover_type="UPPER",
        drawn_pcs=4,
        success_pcs=3,
        ng_pcs=1,
    )
    assert payload.drawn_pcs == 4

    with pytest.raises(ValidationError):
        CartonSupplyReport(
            task_id="task-1",
            product_code="548",
            carton_id="carton-1",
            cover_type="SIDE",
            drawn_pcs=4,
            success_pcs=3,
            ng_pcs=1,
        )
    with pytest.raises(ValidationError):
        CartonSupplyReport(
            task_id="task-1",
            product_code="548",
            carton_id="carton-1",
            cover_type="UPPER",
            drawn_pcs=4,
            success_pcs=2,
            ng_pcs=1,
        )
    with pytest.raises(ValidationError):
        CartonSupplyReport(
            task_id="task-1",
            product_code="548",
            carton_id="carton-1",
            cover_type="UPPER",
            drawn_pcs=True,
            success_pcs=1,
            ng_pcs=0,
        )


def test_quantity_discrepancy_report_requires_nonnegative_strict_counts():
    assert (
        discrepancy.CartonQuantityDiscrepancyReport(
            task_id="task-1",
            carton_id="carton-1",
            expected_remaining_pcs=2,
            observed_remaining_pcs=1,
        ).observed_remaining_pcs
        == 1
    )
    with pytest.raises(ValidationError):
        discrepancy.CartonQuantityDiscrepancyReport(
            task_id="task-1",
            carton_id="carton-1",
            expected_remaining_pcs=-1,
            observed_remaining_pcs=0,
        )
