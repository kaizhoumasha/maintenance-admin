from app.businesses._components.rack_dispatch.composition import COMPONENT as RACK_DISPATCH

from .definition import DEFINITION as DEFINITION
from .ecs_command import (
    ApplyCountDecision,
    ApplyPkgDecision,
    ApplyVerifyDecision,
    PutToBin,
    PutToRack,
)

ENTRY_MODULES = (
    "app.businesses.xray.ecs_event.scan_completed",
    "app.businesses.xray.ecs_event.xray_count_completed",
    "app.businesses.xray.ecs_event.material_arrived",
    "app.businesses.xray.ecs_event.ng_discharged",
    "app.businesses.xray.ecs_event.xray_ng_requested",
    "app.businesses.xray.request.inbound_xray_pkg_decide_v1",
    "app.businesses.xray.request.inbound_xray_count_decide_v1",
    "app.businesses.xray.request.inbound_xray_verify_decide_v1",
    "app.businesses.xray.request.inbound_xray_put_target_decide_v1",
    "app.businesses.xray.request.inbound_xray_put_report_v1",
    "app.businesses.xray.request.inbound_xray_ng_report_v1",
)
MODEL_MODULES = ("app.businesses.xray.models",)
COMMANDS = (ApplyPkgDecision, ApplyCountDecision, ApplyVerifyDecision, PutToRack, PutToBin)
PROGRESSION = "scan_pending"
COMPONENTS = (RACK_DISPATCH,)


def build_service(capabilities):
    from pydantic import TypeAdapter

    from app.businesses._components.rack_dispatch.service import RackDispatch
    from app.core import get_settings

    from .contracts import Identifier
    from .racks import XrayRacks
    from .request import inbound_xray_count_decide_v1 as count_decide
    from .request import inbound_xray_ng_report_v1 as ng_report
    from .request import inbound_xray_pkg_decide_v1 as pkg_decide
    from .request import inbound_xray_put_report_v1 as put_report
    from .request import inbound_xray_put_target_decide_v1 as put_target_decide
    from .request import inbound_xray_verify_decide_v1 as verify_decide
    from .service import XrayService

    requests = {
        "ENTRY": (pkg_decide.OPERATION, pkg_decide.PkgDecide),
        "COUNT": (count_decide.OPERATION, count_decide.CountDecide),
        "VERIFY": (verify_decide.OPERATION, verify_decide.VerifyDecide),
        "OUTLET": (put_target_decide.OPERATION, put_target_decide.PutTargetDecide),
        "PUT_REPORT": (put_report.OPERATION, put_report.PutReport),
        "NG_REPORT": (ng_report.OPERATION, ng_report.NgReport),
    }
    settings = get_settings()
    racks = XrayRacks(RackDispatch(DEFINITION.code, capabilities))
    outlet_ng_locations = TypeAdapter(dict[Identifier, Identifier]).validate_python(
        settings.XRAY_OUTLET_NG_LOCATIONS, strict=True
    )
    return XrayService(
        capabilities,
        requests,
        racks,
        outlet_ng_locations=outlet_ng_locations,
    )
