from typing import Literal, Self

from pydantic import ConfigDict, model_validator

from app.integrations.wms_callback.operation import CallbackPayload

from .contracts import Identifier, Incoming, Mode, NgStage, NonnegativeInt, Text, UUIDText


class ReelEventData(Incoming, CallbackPayload):
    model_config = ConfigDict(strict=True, extra="ignore")

    event_id: UUIDText
    reel_id: UUIDText

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_barcode(cls, value):
        if isinstance(value, dict) and "barcode" in value:
            raise ValueError("barcode is no longer accepted; use old_barcode")
        return value


class DeviceOutcome(ReelEventData):
    reason_code: Text | None = None
    reason_message: Text | None = None

    def check_reason(self, succeeded: bool):
        if succeeded:
            valid = self.reason_code is None and self.reason_message is None
        else:
            valid = self.reason_code is not None and self.reason_message is not None
        if not valid:
            raise ValueError("only NG requires both reason fields")


class ScanData(DeviceOutcome):
    scan_stage: Literal["ENTRY", "VERIFY"]
    scan_status: Literal["OK", "NG"]
    old_barcode: Text | None = None
    new_barcode: Text | None = None
    template_id: Identifier | None = None

    @model_validator(mode="before")
    @classmethod
    def no_null(cls, value):
        if (
            isinstance(value, dict)
            and value.get("scan_stage") == "ENTRY"
            and value.get("scan_status") == "NG"
            and value.get("old_barcode") is None
        ):
            value = {key: item for key, item in value.items() if key != "old_barcode"}
        return super().no_null(value)

    @model_validator(mode="after")
    def stage_fields(self) -> Self:
        ok = self.scan_status == "OK"
        self.check_reason(ok)
        if self.scan_stage == "ENTRY":
            valid = self.template_id is not None and self.new_barcode is None
            valid = valid and (not ok or self.old_barcode is not None)
        else:
            valid = self.old_barcode is not None and (not ok or self.new_barcode is not None)
        if not valid:
            raise ValueError("invalid scan fields for this stage")
        return self


class CountData(DeviceOutcome):
    old_barcode: Text | None = None
    template_id: Identifier
    count_status: Literal["OK", "NG"]
    qty: NonnegativeInt | None = None

    @model_validator(mode="before")
    @classmethod
    def no_null(cls, value):
        if isinstance(value, dict) and value.get("old_barcode") is None:
            value = {key: item for key, item in value.items() if key != "old_barcode"}
        return super().no_null(value)

    @model_validator(mode="after")
    def quantity_and_reason(self) -> Self:
        ok = self.count_status == "OK"
        self.check_reason(ok)
        if ok != (self.qty is not None):
            raise ValueError("only OK requires qty")
        return self


class ArrivalData(ReelEventData):
    old_barcode: Text | None = None
    mode: Mode
    ready_for_pick: bool
    new_barcode: Text | None = None

    @model_validator(mode="before")
    @classmethod
    def no_null(cls, value):
        if isinstance(value, dict) and value.get("old_barcode") is None:
            value = {key: item for key, item in value.items() if key != "old_barcode"}
        return super().no_null(value)

    @model_validator(mode="after")
    def pickup_evidence(self) -> Self:
        if not self.ready_for_pick or (self.mode == "COUNTED") != (self.new_barcode is not None):
            raise ValueError("expected a ready reel with mode-specific barcodes")
        return self


class NgDischargedData(ReelEventData):
    stage: NgStage
    old_barcode: Text | None = None
    new_barcode: Text | None = None
    reason: Text
    reason_code: Text | None = None

    @model_validator(mode="before")
    @classmethod
    def no_null(cls, value):
        if isinstance(value, dict) and value.get("old_barcode") is None:
            value = {key: item for key, item in value.items() if key != "old_barcode"}
        return super().no_null(value)


class OutletNgDischargedData(Incoming, CallbackPayload):
    event_id: UUIDText
    reel_id: UUIDText
    stage: Literal["OUTLET"]
    command_code: UUIDText
    barcode: Text
    ng_location_code: Identifier
    reason_code: Text
    reason: Text


class NgRequestedData(ReelEventData):
    source_event_id: UUIDText
    reason_code: Text
    reason_message: Text
