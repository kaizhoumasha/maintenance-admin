"""One deployed composition, shared by API and worker in every environment."""

from dataclasses import replace
from datetime import UTC, datetime
from functools import cache

from pydantic import TypeAdapter, ValidationError

from app.businesses._components.rack_dispatch.composition import COMPONENT

from .contracts import Reference
from .definition import DEFINITION as DEFINITION
from .ecs_command import MoveForward, MoveToNg, PutToBin

ENTRY_MODULES = (
    "app.businesses.coarse_sorting.ecs_event.scan_completed",
    "app.businesses.coarse_sorting.request.inbound_coarse_sorting_validate_bind_v1",
    "app.businesses.coarse_sorting.request.inbound_coarse_sorting_storage_allocate_v1",
    "app.businesses.coarse_sorting.request.inbound_coarse_sorting_execution_report_v1",
)
MODEL_MODULES = ("app.businesses.coarse_sorting.models",)
COMMANDS = (MoveForward, MoveToNg, PutToBin)
COMPONENTS = (COMPONENT,)
PROGRESSION = "scan_pending"
LOCATIONS = TypeAdapter(dict[Reference, Reference])


def validate_configuration(settings) -> None:
    from app.reliable.config import parse_reliable_config, targets_for_protocol

    targets = parse_reliable_config(settings).targets
    if not targets:
        return
    for protocol in ("wms-decisions", "wms-facts", "wms-transport"):
        names = targets_for_protocol(targets, protocol)
        if len(names) != 1 or targets[names[0]].address_mode != "STATIC":
            raise ValueError(
                f"Coarse sorting integration requires one STATIC target for {protocol}"
            )
    for name in ("COARSE_SORTING_OUTPUT_LOCATIONS", "COARSE_SORTING_NG_LOCATIONS"):
        try:
            LOCATIONS.validate_python(getattr(settings, name), strict=True)
        except ValidationError:
            raise ValueError(f"{name} must map workline codes to valid locations") from None


@cache
def register_requests() -> None:
    from app.integrations.wms_request import Endpoint, request_operation

    from .contracts import ALLOCATE, REPORT
    from .request.inbound_coarse_sorting_execution_report_v1 import ExecutionReport
    from .request.inbound_coarse_sorting_storage_allocate_v1 import StorageAllocate

    request_operation(ALLOCATE, Endpoint.DECISIONS, requires_business_owner=True)(StorageAllocate)
    request_operation(REPORT, Endpoint.FACTS, requires_business_owner=True)(ExecutionReport)


def build_service(capabilities):
    from app.core import get_settings

    settings = get_settings()
    return replace(
        build_rack_service(
            capabilities,
            output_locations=settings.COARSE_SORTING_OUTPUT_LOCATIONS,
            clock=lambda: datetime.now(UTC),
        ),
        ng_locations=settings.COARSE_SORTING_NG_LOCATIONS or None,
    )


def build_direct_put_service(capabilities, *, output_locations, clock):
    from .request.inbound_coarse_sorting_execution_report_v1 import ExecutionReport
    from .request.inbound_coarse_sorting_storage_allocate_v1 import StorageAllocate
    from .service import DirectPutContracts

    return replace(
        _build_base_service(capabilities),
        direct_put_contracts=DirectPutContracts(
            StorageAllocate, ExecutionReport, dict(output_locations)
        ),
        clock=clock,
    )


def build_ng_service(capabilities, *, ng_locations):
    locations = TypeAdapter(dict[str, Reference]).validate_python(dict(ng_locations), strict=True)
    return replace(_build_base_service(capabilities), ng_locations=locations)


def _build_base_service(capabilities):
    from .models import CoarseSortingAction, CoarseSortingJob
    from .request.inbound_coarse_sorting_validate_bind_v1 import ValidateBind
    from .service import CoarseSortingService

    return CoarseSortingService(
        CoarseSortingJob.__table__, capabilities, ValidateBind, CoarseSortingAction.__table__
    )


def build_rack_service(capabilities, *, output_locations, clock):
    from app.businesses._components.rack_dispatch.service import RackDispatch

    from .models import RackPreparation

    return replace(
        build_direct_put_service(capabilities, output_locations=output_locations, clock=clock),
        preparation_table=RackPreparation.__table__,
        rack_dispatch=RackDispatch("coarse_sorting", capabilities),
    )
