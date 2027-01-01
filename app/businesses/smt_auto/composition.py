"""SMT AUTO business composition."""

from app.businesses._components.bin_roller.composition import COMPONENT as BIN_ROLLER
from app.businesses._components.rack_dispatch.composition import COMPONENT as RACK_DISPATCH
from app.businesses._components.sorting_task.composition import COMPONENT as SORTING_TASK

from .definition import DEFINITION as DEFINITION
from .ecs_command import PickAndPut

COMPONENTS = (SORTING_TASK, BIN_ROLLER, RACK_DISPATCH)
COMMANDS = (PickAndPut,)
MODEL_MODULES = ("app.businesses.smt_auto.models", "app.businesses.smt_auto.material_models")
ENTRY_MODULES = (
    "app.businesses.smt_auto.ecs_event.scan_completed",
    "app.businesses.smt_auto.callback.putaway_source_rack_exhausted_v1",
    "app.businesses.smt_auto.request.putaway_work_plan_v1",
    "app.businesses.smt_auto.request.putaway_material_decide_v1",
    "app.businesses.smt_auto.request.putaway_material_movement_report_v1",
    "app.businesses.smt_auto.request.putaway_source_empty_decide_v1",
    "app.businesses.smt_auto.request.outbound_bin_work_plan_v1",
    "app.businesses.smt_auto.request.outbound_return_rack_work_plan_v1",
    "app.businesses.smt_auto.request.outbound_bin_material_decide_v1",
    "app.businesses.smt_auto.request.outbound_rackslot_material_decide_v1",
    "app.businesses.smt_auto.request.outbound_material_movement_report_v1",
    "app.businesses.smt_auto.request.outbound_source_empty_decide_v1",
)
PROGRESSION = "scan_pending"


def build_service(capabilities):
    from .service import SmtAutoService

    return SmtAutoService(capabilities)
