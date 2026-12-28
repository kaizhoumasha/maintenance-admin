from .definition import DEFINITION as DEFINITION
from .ecs_command import CartonLoadRequest, MoveBackward, OpenCarton, PickAndPut, TaskCompleted
from .request.opening_machine_carton_validate_v1 import CartonValidate
from .request.opening_machine_task_started_v1 import TaskStarted
from .request.opening_machine_task_supply_report_v1 import TaskSupplyReport

ENTRY_MODULES = (
    "app.businesses.opening_machine.ecs_event.scan_completed",
    "app.businesses.opening_machine.ecs_event.carton_arrived",
    "app.businesses.opening_machine.callback.opening_machine_task_issued_v1",
    "app.businesses.opening_machine.callback.opening_machine_task_submit_v1",
    "app.businesses.opening_machine.callback.opening_machine_task_quantity_updated_v1",
    "app.businesses.opening_machine.callback.opening_machine_task_cancelled_v1",
    "app.businesses.opening_machine.callback.opening_machine_task_completed_v1",
    "app.businesses.opening_machine.request.opening_machine_task_started_v1",
    "app.businesses.opening_machine.request.opening_machine_station_event_report_v1",
    "app.businesses.opening_machine.request.opening_machine_pallet_replenishment_v1",
    "app.businesses.opening_machine.request.opening_machine_carton_validate_v1",
    "app.businesses.opening_machine.request.opening_machine_carton_supply_report_v1",
    "app.businesses.opening_machine.request.opening_machine_carton_quantity_discrepancy_report_v1",
    "app.businesses.opening_machine.request.opening_machine_task_supply_report_v1",
)
MODEL_MODULES = ("app.businesses.opening_machine.models",)
COMMANDS = (PickAndPut, OpenCarton, CartonLoadRequest, MoveBackward, TaskCompleted)
PROGRESSION = "scan_pending"


def build_service(capabilities):
    from .service import OpeningMachineService

    return OpeningMachineService(capabilities, TaskStarted, TaskSupplyReport, CartonValidate)
