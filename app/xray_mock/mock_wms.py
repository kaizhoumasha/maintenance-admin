"""Test decisions for the existing local Mock WMS endpoint."""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hmac import compare_digest
from secrets import randbelow

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.businesses._components.rack_dispatch.service import XRAY_SOURCES
from app.businesses.xray.contracts import (
    CountOk,
    LabelVariables,
    PositiveNumber,
    RackAccept,
    Strict,
    Text,
)
from app.businesses.xray.definition import DEFINITION
from app.businesses.xray.racks import RackPoint
from app.businesses.xray.request import inbound_xray_count_decide_v1 as count
from app.businesses.xray.request import inbound_xray_pkg_decide_v1 as pkg
from app.businesses.xray.request import inbound_xray_put_target_decide_v1 as outlet
from app.businesses.xray.request import inbound_xray_verify_decide_v1 as verify
from app.core.clock import unix_ms
from app.core.identifiers import validate_uuid7
from app.integrations.wms_request.adapter import mock_signature
from app.models import WorkLine

from .mock_storage import MockDecision

SAMPLE_BARCODE = re.compile(r"P[^,\x00]+,Q[0-9]+,M[^,\x00]+,D[^,\x00]+,L[^,\x00]+,S[^,\x00]+")
SPKG_REVISION = re.compile(r"^(?P<base>.+)\^(?P<revision>[0-9]+)$")
OPERATIONS = {
    pkg.OPERATION: pkg.PkgDecide,
    count.OPERATION: count.CountDecide,
    verify.OPERATION: verify.VerifyDecide,
    outlet.OPERATION: outlet.PutTargetDecide,
}
WAIT = {"result": "WAIT", "retry_after_ms": 5000}
TRANSIT = {"result": "ACCEPT", "target_locator": {"type": "TRANSIT_BIN"}}
INVALID = (422, "REJECTED", {"reason_code": "INVALID_DATA"})
CONFLICT = (409, "CONFLICT", {"reason_code": "IDEMPOTENCY_CONFLICT"})
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _next_spkg(old_barcode: str) -> str:
    spkg = old_barcode.rsplit(",", 1)[-1]
    match = SPKG_REVISION.fullmatch(spkg)
    if match is None:
        return f"{spkg}^1"
    return f"{match.group('base')}^{int(match.group('revision')) + 1}"


def _qr_code(old_barcode: str, qty: int) -> tuple[str, str]:
    parts = old_barcode.split(",")
    if len(parts) != 6 or not parts[0].startswith("P") or not parts[5].startswith("S"):
        spkg = _next_spkg(old_barcode)
        return spkg, spkg
    parts[1] = f"Q{qty}"
    spkg = _next_spkg(old_barcode)
    parts[5] = spkg
    return spkg, ",".join(parts)


class RandomMockSettings(Strict):
    reel_thickness: PositiveNumber
    rack_barcode_prefix: Text | None = None


def authorizes_fixed_rack(targets: dict, barcode: str | None, plan: dict, rack_id: str) -> bool:
    if (
        plan["result"] != "ACCEPT"
        or plan["target_locator"]["rack_id"] != rack_id
        or plan.get("target_preparation") is not None
    ):
        return False
    settings = targets.get("random", {})
    prefix = settings.get("rack_barcode_prefix")
    if not prefix:
        return plan == targets.get(barcode)
    return (
        barcode is not None
        and barcode.startswith(prefix)
        and plan.get("reel_diameter") == 7
        and plan.get("reel_thickness") == settings["reel_thickness"]
    )


class XrayWmsMock:
    def __init__(self, targets, rack_settings):
        self.targets = {}
        self.random_settings = {}
        self.fixed_lines = set()
        self.prefix_racks = {}
        slot_owners = {}

        def claim_slot(line, rack_id, face, layer, column):
            position = (rack_id, face, layer, column)
            owner = slot_owners.setdefault(position, line)
            if owner != line:
                raise ValueError(f"{line} and {owner}: overlapping fixed rack slot {position}")

        for line, raw_targets in targets.items():
            if set(raw_targets) == {"random"}:
                self.random_settings[line] = RandomMockSettings.model_validate(
                    raw_targets["random"]
                )
                if self.random_settings[line].rack_barcode_prefix:
                    point = RackPoint.model_validate(rack_settings.get(line))
                    if not point.fixed_test_rack:
                        raise ValueError(f"{line}: barcode prefix requires a fixed test rack")
                    for face, slots in point.slots.items():
                        for slot in slots.values():
                            claim_slot(
                                line, point.fixed_test_rack, face, slot.rack_layer, slot.rack_column
                            )
                    self.prefix_racks[line] = point
                continue
            if (
                line not in rack_settings
                or len(raw_targets) != 2
                or any(not SAMPLE_BARCODE.fullmatch(barcode) for barcode in raw_targets)
            ):
                raise ValueError(
                    f"{line}: X-Ray mock requires two full sample barcodes and a rack point"
                )
            point = RackPoint.model_validate(rack_settings[line])
            mapped = {
                barcode: RackAccept.model_validate(raw) for barcode, raw in raw_targets.items()
            }
            locations = [target.target_locator for target in mapped.values()]
            if len({(loc.rack_id, loc.rack_face) for loc in locations}) != 1 or len(
                {loc.slot_id for loc in locations}
            ) != len(locations):
                raise ValueError(f"{line}: X-Ray mock requires two slots on the same rack face")
            for loc in locations:
                slot = point.slots.get(loc.rack_face, {}).get(loc.slot_id)
                if (
                    loc.location_code != point.location_code
                    or (point.fixed_test_rack and loc.rack_id != point.fixed_test_rack)
                    or slot is None
                    or (slot.rack_layer, slot.rack_column) != (loc.rack_layer, loc.rack_column)
                ):
                    raise ValueError(f"{line}: X-Ray mock slot must match XRAY_RETURN_RACKS")
                if point.fixed_test_rack:
                    claim_slot(line, loc.rack_id, loc.rack_face, loc.rack_layer, loc.rack_column)
            self.targets[line] = mapped
            if point.fixed_test_rack:
                self.fixed_lines.add(line)
        # shortcut: single-worker memory; use durable reservations if runs must survive restart.
        self._replies = {}
        self._issued_labels = {}
        self._issued_labels_by_material = {}
        self._reserved = {}
        self._lock = asyncio.Lock()

    async def answer(self, app, session, sent, raw, signature):
        operation = sent.get("operation")
        line = sent["data"].get("workline_code")
        if not isinstance(operation, str) or operation not in OPERATIONS:
            return None
        if not isinstance(line, str) or (
            line not in self.targets and line not in self.random_settings
        ):
            return None
        timestamp = unix_ms(datetime.now(UTC))
        if not compare_digest(signature.encode(), mock_signature(raw)):
            return (401, "UNAUTHORIZED", {}, timestamp)
        try:
            operation_id = validate_uuid7(sent["operation_id"])
            payload = OPERATIONS[operation].model_validate(sent["data"])
        except (TypeError, ValueError):
            return (*INVALID, timestamp)
        if line in self.random_settings:
            try:
                return await self._answer_random(session, payload, operation_id, raw, timestamp)
            except (ValidationError, OverflowError, ValueError):
                return (*INVALID, timestamp)
        async with self._lock:
            if original := self._replies.get(operation_id):
                old_request, response = original
                return response if old_request == sent else (*CONFLICT, timestamp)
            try:
                data = await self._decide(app, session, payload, operation_id)
            except (ValidationError, OverflowError, ValueError):
                return (*INVALID, timestamp)
            response = (200, "DECIDED", data, timestamp)
            self._replies[operation_id] = (sent, response)
            return response

    async def _answer_random(self, session, payload, operation_id, raw, timestamp):
        digest = sha256(raw).hexdigest()
        async with session.begin():
            if (
                isinstance(payload, outlet.PutTargetDecide)
                and payload.workline_code in self.prefix_racks
            ):
                # Serialize slot allocation across Mock API processes.
                line = await session.scalar(
                    select(WorkLine)
                    .where(WorkLine.line_code == payload.workline_code)
                    .with_for_update()
                )
            else:
                line = None
            original = await session.get(MockDecision, operation_id)
            if original is None:
                data = await self._decide_random(session, payload, operation_id, line)
                label = data.get("label_variables")
                insert = (
                    pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
                )
                created = await session.scalar(
                    insert(MockDecision)
                    .values(
                        operation_id=operation_id,
                        request_digest=digest,
                        timestamp=timestamp,
                        data=data,
                        workline_code=payload.workline_code,
                        original_barcode=payload.barcode if label else None,
                        issued_spkg=None,
                    )
                    .on_conflict_do_nothing(index_elements=[MockDecision.operation_id])
                    .returning(MockDecision.operation_id)
                )
                if created is not None:
                    return 200, "DECIDED", data, timestamp
                original = await session.get(MockDecision, operation_id)
            if original.request_digest != digest:
                return (*CONFLICT, timestamp)
            return 200, "DECIDED", original.data, original.timestamp

    async def _decide_random(self, session, payload, operation_id, line):
        settings = self.random_settings[payload.workline_code]
        if isinstance(payload, pkg.PkgDecide):
            if (
                not payload.barcode.startswith(settings.rack_barcode_prefix)
                if settings.rack_barcode_prefix
                else randbelow(20) == 0
            ):
                return {"result": "BYPASS_COUNT"}
            return {
                "result": "COUNT_REQUIRED",
                "reel_thickness": settings.reel_thickness,
            }
        if isinstance(payload, count.CountDecide):
            return self._count_reply(payload, operation_id)
        if isinstance(payload, outlet.PutTargetDecide) and payload.mode == "BYPASS":
            return TRANSIT
        if isinstance(payload, outlet.PutTargetDecide):
            decisions = list(
                await session.scalars(
                    select(MockDecision).where(MockDecision.workline_code == payload.workline_code)
                )
            )
            original_barcode = next(
                (
                    item.original_barcode
                    for item in decisions
                    if item.data.get("label_variables", {}).get("QrCode") == payload.barcode
                ),
                None,
            )
            if original_barcode is None:
                raise ValueError("outlet barcode was not issued for this workline")
            point = self.prefix_racks.get(payload.workline_code)
            if point is None or not original_barcode.startswith(settings.rack_barcode_prefix):
                return TRANSIT
            if (
                line is None
                or not line.is_enabled
                or line.business_code != DEFINITION.code
                or line.position_bindings.get("RETURN_RACK") != point.location_code
            ):
                return WAIT
            face, slots = next(iter(point.slots.items()))
            occupied = {
                locator["slot_id"]
                for item in decisions
                if (locator := item.data.get("target_locator"))
                and locator.get("rack_id") == point.fixed_test_rack
                and locator.get("rack_face") == face
            }
            for slot_id, slot in sorted(
                slots.items(), key=lambda item: (item[1].rack_layer, item[1].rack_column)
            ):
                if slot_id in occupied:
                    continue
                return RackAccept.model_validate(
                    {
                        "result": "ACCEPT",
                        "target_locator": {
                            "type": "RACK_SLOT",
                            "location_code": point.location_code,
                            "rack_id": point.fixed_test_rack,
                            "rack_face": face,
                            "slot_id": slot_id,
                            **slot.model_dump(),
                        },
                        "reel_diameter": 7,
                        "reel_thickness": settings.reel_thickness,
                    }
                ).model_dump(mode="json")
            return WAIT
        candidates = await session.scalars(
            select(MockDecision)
            .where(
                MockDecision.workline_code == payload.workline_code,
                MockDecision.original_barcode == payload.barcode,
            )
            .order_by(MockDecision.timestamp.desc(), MockDecision.operation_id.desc())
        )
        original = next(
            (
                item
                for item in candidates
                if item.data.get("label_variables", {}).get("QQTYPC") == str(payload.actual_qty)
            ),
            None,
        )
        expected_qr = _qr_code(payload.barcode, payload.actual_qty)[1] if original else None
        label_matches = expected_qr is not None and payload.new_barcode == expected_qr
        return self._verify_reply(payload, label_matches)

    async def _decide(self, app, session, payload, operation_id):
        counted = payload.barcode in self.targets[payload.workline_code]
        if isinstance(payload, pkg.PkgDecide):
            if counted:
                target = self.targets[payload.workline_code][payload.barcode]
                return {"result": "COUNT_REQUIRED", "reel_thickness": target.reel_thickness}
            return {"result": "BYPASS_COUNT"}
        if isinstance(payload, outlet.PutTargetDecide):
            if payload.mode == "BYPASS":
                if counted:
                    raise ValueError("invalid bypass barcode")
                return TRANSIT
            original = self._issued_labels.get(payload.new_barcode)
            if original is None or original[0] != payload.workline_code:
                raise ValueError("outlet barcode was not issued for this workline")
            return await self._rack_target(app, session, payload, original[1])
        if not counted:
            raise ValueError("unknown counted barcode")

        material = (payload.workline_code, payload.barcode)
        if isinstance(payload, count.CountDecide):
            response = self._count_reply(payload, operation_id)
            qr_code = response["label_variables"]["QrCode"]
            self._issued_labels[qr_code] = material
            self._issued_labels_by_material[
                (payload.workline_code, payload.barcode, payload.actual_qty)
            ] = qr_code
            return response
        if isinstance(payload, verify.VerifyDecide):
            label = self._issued_labels_by_material.get(
                (payload.workline_code, payload.barcode, payload.actual_qty)
            )
            return self._verify_reply(payload, payload.new_barcode == label)

    @staticmethod
    def _count_reply(payload, operation_id):
        if SAMPLE_BARCODE.fullmatch(payload.barcode):
            part, _, manufacturer, date, lot, _ = payload.barcode.split(",")
            part, manufacturer, date, lot = part[1:], manufacturer[1:], date[1:], lot[1:]
        else:
            part, manufacturer, date, lot = "TEST-PART", "TEST-MPN", "260101", "TEST-LOT"
        spkg, qr_code = _qr_code(payload.barcode, payload.actual_qty)
        variables = LabelVariables(
            ID=payload.template_id,
            PHHPN=part,
            SPKG=spkg,
            QrCode=qr_code,
            MMfrPN=manufacturer,
            VVendor="M000000000",
            QQTYPC=str(payload.actual_qty),
            Location="",
            DDC=date,
            DateTime=(EPOCH + timedelta(milliseconds=payload.observed_at)).strftime(
                "%Y-%m-%d %H:%M:%S"
            ),
            LLC=lot,
        )
        return CountOk(result="OK", label_variables=variables).model_dump(mode="json")

    @staticmethod
    def _verify_reply(payload, label_matches):
        if label_matches and payload.scan_status == "OK":
            return {"result": "OK"}
        return {
            "result": "NG",
            "reason_code": "VERIFY_MISMATCH",
            "reason_message": "CCD did not read the QrCode issued for this reel",
        }

    async def _rack_target(self, app, session, payload, original_barcode):
        target = self.targets[payload.workline_code][original_barcode]
        loc = target.target_locator
        line = await session.scalar(
            select(WorkLine).where(
                WorkLine.line_code == payload.workline_code,
                WorkLine.business_code == DEFINITION.code,
                WorkLine.is_enabled,
            )
        )
        if line is None or line.position_bindings.get("RETURN_RACK") != loc.location_code:
            return WAIT
        dispatch = app.state.business_runtime.services[DEFINITION.code].components["rack_dispatch"]
        scope = {
            "work_line_id": line.id,
            "point": loc.location_code,
            "source_kinds": XRAY_SOURCES,
        }
        fixed = payload.workline_code in self.fixed_lines
        ready = () if fixed else await dispatch.get_point_preparations(session, **scope)
        plan = target.model_dump(mode="json")
        if not fixed and not (
            len(ready) == 1
            and (ready[0].origin.rack_id, ready[0].actual_face) == (loc.rack_id, loc.rack_face)
        ):
            if ready or await dispatch.jobs(session, **scope, pending=True):
                return WAIT
            if await dispatch.has_position_conflict(session, point=loc.location_code):
                return WAIT
            plan["target_preparation"] = "REPLACE"
        key = (loc.rack_id, loc.rack_face, loc.slot_id)
        owner = (payload.workline_code, payload.barcode)
        return plan if self._reserved.setdefault(key, owner) == owner else WAIT
