import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core import get_settings
from app.core.clock import unix_ms
from app.core.identifiers import validate_uuid7
from app.core.strict_json import canonical_digest, json_object
from app.integrations.model_payload import validated_model_payload
from app.models import ReliableDeliveryAttempt, ReliableMessage
from app.reliable import EnqueueResult, MessageDraft, MessageStatus, Outbox
from app.reliable.config import parse_reliable_config, target_config_hint, targets_for_protocol
from app.reliable.types import REPLACEMENT_PENDING
from app.transactions import retry_value

from .adapter import ADAPTERS, PROTOCOL_OF
from .operation import Endpoint, InvalidRequestPayload, UnknownOperation, operations
from .results import WmsRequestResult, get_result


class WmsRequests:
    """在调用方事务内校验并冻结一条出站消息后入队;不提交、不发网。

    `operation_id` 由调用方生成并随业务记录保存;同一身份的重复调用必须复用原值。入队后请求字节
    即冻结:同身份、同 Payload 的重复调用返回原消息引用(时间戳不参与比较,由适配器的
    `same_request` 判定),同身份改换 Payload 抛 `DuplicateMessage`。
    """

    def __init__(
        self,
        outbox: Outbox | None = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        owner_domain: str | None = None,
        contract_consumers: Callable[[tuple[str, str, str | None]], frozenset[str]] | None = None,
        target_overrides: Mapping[str, str] | None = None,
    ):
        self._outbox, self.clock = outbox, clock
        self.owner_domain, self.contract_consumers = owner_domain, contract_consumers
        self.target_overrides = dict(target_overrides or {})

    @property
    def outbox(self) -> Outbox:
        if self._outbox is None:
            targets = parse_reliable_config(get_settings()).targets
            from app.integrations import history as history_records

            self._outbox = Outbox(targets, ADAPTERS, clock=self.clock, records=history_records)
        return self._outbox

    def target(self, protocol: str, *, explicit: str | None = None) -> str:
        if explicit is not None:
            config = self.outbox.targets.get(explicit)
            if (
                config is None
                or config.protocol != protocol
                or not config.explicit_only
                or config.address_mode != "STATIC"
            ):
                raise ValueError(
                    f"Expected explicit-only static target {explicit!r} for {protocol}"
                )
            return explicit
        override = self.target_overrides.get(protocol)
        if override is not None:
            config = self.outbox.targets.get(override)
            if config is None or config.protocol != protocol or config.address_mode != "STATIC":
                raise ValueError(
                    f"Expected non-explicit target {override!r} for protocol {protocol!r}"
                )
            return override
        names = targets_for_protocol(self.outbox.targets, protocol)
        if len(names) != 1:
            raise RuntimeError(
                f"RELIABLE_TARGETS 需要恰好一个 protocol={protocol} 的目标,当前有 {names or '无'}"
                + target_config_hint(self.outbox.targets, protocol)
            )
        return names[0]

    async def get_result(
        self,
        session: AsyncSession,
        *,
        message_id: int,
        operation: str,
        operation_id: str,
        stopped_reason: str | None = None,
    ) -> WmsRequestResult:
        return await get_result(
            session,
            message_id=message_id,
            operation=operation,
            operation_id=operation_id,
            stopped_reason=stopped_reason,
        )

    async def record_decision_correction(
        self,
        session: AsyncSession,
        payload: BaseModel,
        *,
        original: WmsRequestResult,
        replacement_operation_id: str,
    ) -> EnqueueResult | None:
        """Record an explicitly approved replacement without rewriting the terminal response."""
        old = await self._lock_original(
            session,
            message_id=original.message_id,
            operation=original.operation,
            operation_id=original.operation_id,
        )
        if (
            old is None
            or old.status != MessageStatus.DONE
            or old.superseded_by_message_id is not None
            or old.pause_reason is not None
        ):
            return None
        frozen = json_object(old.frozen_request_wire or b"")
        if (
            frozen is None
            or (frozen.get("operation"), frozen.get("operation_id"))
            != (old.operation, old.operation_id)
            or canonical_digest(frozen.get("data"))
            != canonical_digest(validated_model_payload(payload))
        ):
            return None
        current = await self.get_result(
            session, message_id=old.id, operation=old.operation, operation_id=old.operation_id
        )
        if (
            current != original
            or current.response_state != "VALID"
            or (current.http_status, current.response_code) != (200, "DECIDED")
            or old.target != self.target(PROTOCOL_OF[Endpoint.DECISIONS])
        ):
            return None
        ref = await self.send(session, payload, operation_id=replacement_operation_id)
        new = await session.get(ReliableMessage, ref.message_id)
        if new.id == old.id or new.operation != old.operation or new.target != old.target:
            raise InvalidRequestPayload("replacement changed the original operation or target")
        old.superseded_by_message_id = new.id
        old.pause_reason = "SUPERSEDED_BY_DECISION_CORRECTION"
        return ref

    async def has_decision_correction(
        self,
        session: AsyncSession,
        *,
        original: WmsRequestResult,
        replacement_operation_id: str,
        replacement_message_id: int,
    ) -> bool:
        if self.owner_domain is None or original.delivery_status != MessageStatus.DONE:
            return False
        replacement = aliased(ReliableMessage)
        return (
            await session.scalar(
                select(replacement.id)
                .select_from(ReliableMessage)
                .join(replacement, replacement.id == ReliableMessage.superseded_by_message_id)
                .where(
                    ReliableMessage.id == original.message_id,
                    ReliableMessage.operation == original.operation,
                    ReliableMessage.operation_id == original.operation_id,
                    ReliableMessage.status == MessageStatus.DONE,
                    ReliableMessage.pause_reason == "SUPERSEDED_BY_DECISION_CORRECTION",
                    ReliableMessage.business_key == f"business:{self.owner_domain}",
                    replacement.id == replacement_message_id,
                    replacement.operation_id == replacement_operation_id,
                    replacement.operation == ReliableMessage.operation,
                    replacement.target == ReliableMessage.target,
                    replacement.business_key == ReliableMessage.business_key,
                )
            )
            is not None
        )

    async def _lock_original(self, session, *, message_id, operation, operation_id):
        if self.owner_domain is None:
            raise InvalidRequestPayload("replacement requires an original business owner")
        return await session.scalar(
            select(ReliableMessage)
            .where(
                ReliableMessage.id == message_id,
                ReliableMessage.operation == operation,
                ReliableMessage.operation_id == operation_id,
                ReliableMessage.business_key == f"business:{self.owner_domain}",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def stop_rejected_fact(self, session, *, message_id, operation, operation_id, data):
        """Stop retries only for a matching, observed business rejection under the sender lock."""
        old = await self._lock_original(
            session, message_id=message_id, operation=operation, operation_id=operation_id
        )
        if (
            old is None
            or old.protocol != PROTOCOL_OF[Endpoint.FACTS]
            or old.last_http_status != 422
            or old.last_failure_kind is not None
            or old.lease_id is not None
            or old.superseded_by_message_id is not None
            or old.status
            not in (MessageStatus.PENDING, MessageStatus.FAILED, MessageStatus.ABANDONED)
            or old.pause_reason
            != ("MANUAL_NG_OVERRIDE" if old.status == MessageStatus.ABANDONED else None)
        ):
            return None
        frozen = json_object(old.frozen_request_wire or b"") or {}
        reply = json_object(old.terminal_response_wire or old.last_response_wire or b"") or {}
        detail = reply.get("data")
        if (
            frozen.get("operation") != operation
            or frozen.get("operation_id") != operation_id
            or frozen.get("data") != data
            or reply.get("operation_id") != operation_id
            or reply.get("code") != "REJECTED"
            or type(reply.get("timestamp")) is not int
            or not 0 <= reply["timestamp"] <= 2**63 - 1
            or not isinstance(detail, dict)
            or not isinstance(detail.get("reason_code"), str)
            or not detail["reason_code"]
        ):
            return None
        if old.status == MessageStatus.PENDING:
            old.status = MessageStatus.ABANDONED
            old.pause_reason = "MANUAL_NG_OVERRIDE"
            old.next_attempt_at = None
            old.updated_at = self.clock()
        return dict(
            operation_id=operation_id,
            message_id=message_id,
            http_status=422,
            response_code="REJECTED",
            reason_code=detail["reason_code"],
            timestamp=reply["timestamp"],
        )

    async def fence_replacement(self, session, *, message_id, operation, operation_id):
        """Prevent a fresh attempt once the original is known to be unaccepted."""
        old = await self._lock_original(
            session, message_id=message_id, operation=operation, operation_id=operation_id
        )
        if (
            old is not None
            and old.delivery_snapshot is None
            and old.status in (MessageStatus.PENDING, MessageStatus.SENDING)
            and old.pause_reason in (None, REPLACEMENT_PENDING)
        ):
            old.pause_reason = REPLACEMENT_PENDING
            if (
                old.status == MessageStatus.SENDING
                and old.lease_id is not None
                and old.lease_not_started is True
                and not old.delivery_uncertain
                and old.attempts == old.not_received_count
            ):
                opened = await session.get(ReliableDeliveryAttempt, (old.id, old.lease_id))
                if opened is None:
                    # The sender and recovery both use the same message lock.
                    old.status = MessageStatus.PENDING
                    old.lease_id = old.lease_until = None
                    old.next_attempt_at = old.updated_at = self.clock()

    async def replace_unaccepted(
        self,
        session: AsyncSession,
        payload: BaseModel,
        *,
        message_id: int,
        operation: str,
        operation_id: str,
        replacement_operation_id: str,
    ) -> EnqueueResult | None:
        """Stop the original static delivery and enqueue its replacement atomically."""
        old = await self._lock_original(
            session, message_id=message_id, operation=operation, operation_id=operation_id
        )
        if (
            old is None
            or old.delivery_snapshot is not None
            or old.status
            not in (MessageStatus.PENDING, MessageStatus.STALLED, MessageStatus.EXPIRED)
            or old.lease_id is not None
            or old.lease_until is not None
            or old.delivery_uncertain
            or old.terminal_response_record_id is not None
            or old.attempts != old.not_received_count
        ):
            return None
        unexpected = old.replacement_blocked or await session.scalar(
            select(ReliableDeliveryAttempt.id)
            .where(
                ReliableDeliveryAttempt.message_id == old.id,
                ReliableDeliveryAttempt.exchange_id == old.exchange_id,
                ReliableDeliveryAttempt.response_state == "RESPONSE_OBSERVED",
                or_(
                    ReliableDeliveryAttempt.response_verdict.is_(None),
                    ReliableDeliveryAttempt.response_verdict != "NOT_RECEIVED",
                ),
            )
            .limit(1)
        )
        if unexpected is not None:
            return None
        ref = await self.send(session, payload, operation_id=replacement_operation_id)
        new = await session.get(ReliableMessage, ref.message_id)
        if new.id == old.id or new.operation != old.operation or new.target != old.target:
            raise InvalidRequestPayload("replacement changed the original operation or target")
        now = self.clock()
        old.status = MessageStatus.ABANDONED
        old.pause_reason = "SUPERSEDED_BY_SCAN_CORRECTION"
        old.next_attempt_at = None
        old.updated_at = now
        old.superseded_by_message_id = new.id
        return ref

    async def send(
        self,
        session: AsyncSession,
        payload: BaseModel,
        *,
        operation_id: str,
        scope=None,
        explicit_target: str | None = None,
    ) -> EnqueueResult:
        if scope is not None and scope.owner_domain != self.owner_domain:
            raise InvalidRequestPayload("request scope owner mismatch")
        matches = [item for item in operations().values() if item.data_model is type(payload)]
        if len(matches) > 1:
            raise InvalidRequestPayload("payload model has multiple registered operations")
        if not matches:
            raise UnknownOperation(f"payload model {type(payload).__name__!r} is not registered")
        registered = matches[0]
        operation = registered.name
        shared = (
            not registered.registration_source.local_only
            and registered.registration_source.module.startswith("app.businesses._components.")
        )
        if self.owner_domain is not None:
            if self.contract_consumers is None or self.owner_domain not in self.contract_consumers(
                ("wms_request", operation, None)
            ):
                raise InvalidRequestPayload("business is not an authorized request consumer")
        elif shared:
            raise InvalidRequestPayload("shared formal request requires a bound business")
        elif registered.requires_business_owner:
            raise InvalidRequestPayload("request requires a bound business")
        business_key = None if self.owner_domain is None else "business:" + self.owner_domain
        try:
            validate_uuid7(operation_id)
            data = validated_model_payload(payload)
            raw = json.dumps(
                {
                    "operation_id": operation_id,
                    "operation": operation,
                    "timestamp": retry_value(
                        session,
                        ("wms", self.owner_domain, operation, operation_id),
                        lambda: unix_ms(self.clock()),
                    ),
                    "data": data,
                },
                ensure_ascii=False,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        except ValueError as error:  # 含 pydantic ValidationError 与 UnicodeError
            raise InvalidRequestPayload(str(error)) from None
        draft = MessageDraft(
            self.target(PROTOCOL_OF[registered.endpoint], explicit=explicit_target),
            operation,
            operation_id,
            raw,
            ttl=registered.ttl,
            business_key=business_key,
            scope=scope,
            owner_domain=self.owner_domain,
        )
        reference = await self.outbox.enqueue(session, draft)
        if reference.business_key != business_key:
            raise InvalidRequestPayload(
                "request identity already has a different original business"
            )
        return reference


# 外部调用的统一入口:无需任何接线,首次使用时从配置惰性取得 Outbox 与目标。
wms_requests = WmsRequests()
