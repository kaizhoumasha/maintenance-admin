from functools import partial

from app.integrations.wms_request import DECISIONS_PROTOCOL, FACTS_PROTOCOL
from app.integrations.wms_request.adapter import MOCK_DECISIONS_TARGET


def configure(settings, wms, requests, transit_targets):
    targets = settings.XRAY_WMS_MOCK_TARGETS if settings.ENVIRONMENT == "local" else {}
    if not targets:
        return {}, {}
    if any(
        set(config) == {"random"} and line not in transit_targets
        for line, config in targets.items()
    ):
        raise ValueError("Random X-Ray WMS mock requires XRAY_TRANSIT_TARGETS")

    from .mock_wms import authorizes_fixed_rack

    facts_target = "xray-mock-wms-facts"
    wms.target(DECISIONS_PROTOCOL, explicit=MOCK_DECISIONS_TARGET)
    wms.target(FACTS_PROTOCOL, explicit=facts_target)
    destinations = {
        operation: facts_target if key.endswith("_REPORT") else MOCK_DECISIONS_TARGET
        for key, (operation, _) in requests.items()
    }
    return dict.fromkeys(targets, destinations), {
        line: partial(authorizes_fixed_rack, config) for line, config in targets.items()
    }
