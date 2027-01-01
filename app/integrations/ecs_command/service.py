import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identifiers import uuid7
from app.core.strict_json import canonical_digest
from app.integrations.model_payload import validated_model_payload
from app.models import CallbackReceipt, EcsCommand, EcsResultEvidence
from app.reliable import MessageDraft
from app.reliable.lifecycle import ensure_savepoint_transaction
from app.reliable.types import RETRY_ACK_TIMEOUT, DeliverySnapshot
from app.transactions import retry_value

from .contracts import (
    PROTOCOL_RETRY_WINDOW,
    CommandEnvelope,
    CommandView,
    TriggerResult,
    merge_annexes,
)
from .declaration import command_declaration
from .protocol import NG_DECISION, OPERATION, PROTOCOL
from .routing import RouteSnapshot, UnconfiguredRoutes, retry_window_error


@dataclass(frozen=True)
class CommandOwner:
    domain: str

    def __post_init__(self):
        if not self.domain or "\x00" in self.domain:
            raise ValueError("invalid command owner")


class UnsupportedEcsCommand(ValueError):
    """The active device route cannot accept the declared command contract."""


async def _resolve_source_event(session, owner_domain, source_event_receipt_id, trigger_result):
    if trigger_result is not None:
        parent = EcsCommand
        evidence = EcsResultEvidence
        predecessor = (
            await session.execute(
                select(parent.source_event_receipt_id)
                .join(
                    evidence,
                    (evidence.command_code == parent.command_code)
                    & (evidence.semantic_digest == parent.applied_result_id),
                )
                .where(
                    parent.command_code == trigger_result.command_code,
                    parent.owner_domain == owner_domain,
                    parent.applied_result_id == trigger_result.applied_result_id,
                    evidence.applied.is_(True),
                )
            )
        ).one_or_none()
        if predecessor is None:
            raise ValueError("trigger result is not an applied result of this owner")
        if (
            source_event_receipt_id is not None
            and source_event_receipt_id != predecessor.source_event_receipt_id
        ):
            raise ValueError("source event differs from trigger command source")
        return predecessor.source_event_receipt_id

    if source_event_receipt_id is not None:
        receipt = CallbackReceipt
        found = await session.scalar(
            select(receipt.receipt_id).where(
                receipt.receipt_id == source_event_receipt_id,
                receipt.owner_domain == owner_domain,
                receipt.status_code.between(200, 299),
                or_(
                    (receipt.protocol == "ecs-event") & (receipt.operation == "ecs.event"),
                    receipt.protocol == "wms-callback",
                ),
            )
        )
        if found is None:
            raise ValueError("source event receipt is not accepted for this owner")
    return source_event_receipt_id


class EcsCommands:
    def __init__(
        self,
        outbox,
        target,
        routes=None,
        annexes=None,
        *,
        clock=lambda: datetime.now(UTC),
        authorize_new=None,
    ):
        self.outbox, self.target = outbox, target
        self.routes = routes or UnconfiguredRoutes()
        self.annexes = annexes or {}
        self.clock = clock
        self.authorize_new = authorize_new

    async def create(
        self,
        session,
        *,
        owner,
        call_key,
        device_code,
        timeout_ms,
        command,
        scope=None,
        source_event_receipt_id: int | None = None,
        trigger_result: TriggerResult | None = None,
    ):
        if scope is not None and scope.owner_domain != owner.domain:
            raise ValueError("command scope owner mismatch")
        declaration = command_declaration(type(command))
        binding = declaration.bindings[0]
        params = validated_model_payload(command)

        async def resolve_route():
            if self.authorize_new is not None:
                await self.authorize_new(session, owner, device_code, type(command))
            route = await self.routes.resolve_declared(session, device_code, declaration)
            annex_key = (binding.annex_id, binding.annex_version)
            if annex_key != (route.annex_id, route.annex_version):
                raise UnsupportedEcsCommand("declared command does not match active route annex")
            models = self.annexes.get(annex_key)
            if models is None:
                raise ValueError("confirmed annex required")
            merge_annexes(
                {annex_key: models}, {annex_key: declaration.annex}, source="declared command"
            )
            return route

        return await self._enqueue(
            session,
            owner=owner,
            call_key=call_key,
            device_code=device_code,
            task_type=binding.task_type,
            timeout_ms=timeout_ms,
            params=params,
            resolve_route=resolve_route,
            scope=scope,
            unknown_policy=RETRY_ACK_TIMEOUT if owner.domain == "xray" else "HOLD",
            source_event_receipt_id=source_event_receipt_id,
            trigger_result=trigger_result,
        )

    async def forward_carton_ng(self, session, *, trigger_result: TriggerResult) -> CommandView:
        """Send §3.5 to the ECS that handled the original pick, even after a route change."""
        pick = await session.get(EcsCommand, trigger_result.command_code)
        if (
            pick is None
            or pick.owner_domain != "opening_machine"
            or pick.task_type != "PICK_AND_PUT"
            or pick.applied_result_id != trigger_result.applied_result_id
            or pick.needs_reconciliation
        ):
            raise ValueError("NG requires the original applied opening pick")

        async def resolve_route():
            route = dict(pick.route)
            route["retry_window"] = timedelta(seconds=route["retry_window"])
            return RouteSnapshot(**route)

        return await self._enqueue(
            session,
            owner=CommandOwner(pick.owner_domain),
            call_key=f"NG:{pick.command_code}",
            device_code=pick.device_code,
            task_type=NG_DECISION,
            timeout_ms=None,
            params={"source_command_code": pick.command_code, "decision": "NG"},
            resolve_route=resolve_route,
            trigger_result=trigger_result,
        )

    async def _enqueue(
        self,
        session,
        *,
        owner,
        call_key,
        device_code,
        task_type,
        timeout_ms,
        params,
        resolve_route,
        scope=None,
        unknown_policy="HOLD",
        source_event_receipt_id: int | None = None,
        trigger_result: TriggerResult | None = None,
    ):
        if (
            not isinstance(owner, CommandOwner)
            or not isinstance(call_key, str)
            or not call_key
            or "\x00" in call_key
        ):
            raise ValueError("invalid business identity")
        if source_event_receipt_id is not None and (
            type(source_event_receipt_id) is not int or not 0 < source_event_receipt_id < 2**63
        ):
            raise ValueError("invalid event receipt identity")
        if trigger_result is not None and (
            not isinstance(trigger_result, TriggerResult)
            or any(
                not isinstance(value, str) or not value or "\x00" in value
                for value in (trigger_result.command_code, trigger_result.applied_result_id)
            )
        ):
            raise ValueError("invalid trigger result identity")
        trigger_command_code = trigger_result.command_code if trigger_result else None
        trigger_result_id = trigger_result.applied_result_id if trigger_result else None
        key = hashlib.sha256(call_key.encode()).hexdigest()
        raw_input = json.dumps(
            dict(device_code=device_code, task_type=task_type, timeout=timeout_ms, params=params),
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
        model = EcsCommand
        query = select(model).where(
            model.owner_domain == owner.domain, model.call_key_digest == key
        )

        def compare(row):
            if row.call_key != call_key or row.input_raw != raw_input:
                raise ValueError("business identity has different input")
            if (
                row.trigger_command_code != trigger_command_code
                or row.trigger_result_id != trigger_result_id
                or (
                    (trigger_result is None or source_event_receipt_id is not None)
                    and row.source_event_receipt_id != source_event_receipt_id
                )
            ):
                raise ValueError("business identity has different event or trigger result")

        row = await session.scalar(query)
        if row is not None:
            compare(row)
            await self.outbox.check_scope(
                session,
                target=row.target,
                operation=OPERATION,
                operation_id=row.command_code,
                scope=scope,
            )
            return await self._view(session, row)
        source_event_receipt_id = await _resolve_source_event(
            session, owner.domain, source_event_receipt_id, trigger_result
        )
        route = await resolve_route()
        route_command = "PICK_AND_PUT" if task_type == NG_DECISION else task_type
        if route.device_code != device_code or route_command not in route.commands:
            raise UnsupportedEcsCommand("route/device/action mismatch")
        if (
            not isinstance(route.retry_window, timedelta)
            or route.retry_window != PROTOCOL_RETRY_WINDOW
        ):
            raise retry_window_error()
        now, code, exchange_id = retry_value(
            session,
            (
                "ecs",
                owner.domain,
                call_key,
                raw_input,
                source_event_receipt_id,
                trigger_command_code,
                trigger_result_id,
                route.origin,
                route.annex_id,
                route.annex_version,
            ),
            lambda: (self.clock(), str(uuid7()), uuid7()),
        )
        if task_type == NG_DECISION:
            raw = json.dumps(params, separators=(",", ":")).encode()
        else:
            models = self.annexes.get((route.annex_id, route.annex_version))
            if models is None:
                raise ValueError("confirmed annex required")
            canonical_digest(params)
            # Callers validate original models; serialized JSON is not Python model input.
            if (
                type(timeout_ms) is not int
                or not models.timeout_min_ms <= timeout_ms <= models.timeout_max_ms
            ):
                raise ValueError("timeout is outside the confirmed annex range")
            envelope = CommandEnvelope(
                device_code=device_code,
                command_code=code,
                task_type=task_type,
                priority=1,
                timeout=timeout_ms,
                timestamp=int(now.timestamp() * 1000),
                params=params,
            )
            raw = envelope.model_dump_json().encode()
        if len(raw) > 262144 or any("\x00" in v for v in (device_code, task_type)):
            raise ValueError("invalid command payload")
        snapshot = DeliverySnapshot(route.origin, PROTOCOL, unknown_policy)
        frozen_route = asdict(route)
        frozen_route["retry_window"] = route.retry_window.total_seconds()
        values = dict(
            role="ECS_COMMAND",
            peer_system="ECS",
            protocol=PROTOCOL,
            direction="OUTBOUND",
            interaction_kind="COMMAND",
            identity_kind="COMMAND_CODE",
            identity_value=code,
            target_key=self.target,
            message_type=task_type,
            command_code=code,
            owner_domain=owner.domain,
            call_key=call_key,
            call_key_digest=key,
            input_raw=raw_input,
            device_code=device_code,
            task_type=task_type,
            route=frozen_route,
            request_sha256=hashlib.sha256(raw).hexdigest(),
            target=self.target,
            delivery_snapshot=asdict(snapshot),
            expires_at=now + route.retry_window,
            created_at=now,
            status="QUEUED",
            delivery_status="PENDING",
            blocked=False,
            needs_reconciliation=False,
            source_event_receipt_id=source_event_receipt_id,
            trigger_command_code=trigger_command_code,
            trigger_result_id=trigger_result_id,
        )
        values = {key: value for key, value in values.items() if key in model.__table__.c}
        values.update(id=exchange_id, request_wire=raw)
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        # Savepoint isolates a failed enqueue without rolling back the caller's work.
        await ensure_savepoint_transaction(session)
        async with session.begin_nested():
            winner = await session.scalar(
                insert(model)
                .values(**values)
                .on_conflict_do_nothing(
                    index_elements=["owner_domain", "call_key_digest"],
                    index_where=None,
                )
                .returning(model.id)
            )
            row = await session.scalar(query.execution_options(populate_existing=True))
            compare(row)
            if winner is not None:
                await self.outbox.enqueue(
                    session,
                    MessageDraft(
                        self.target,
                        OPERATION,
                        code,
                        raw,
                        ttl=route.retry_window,
                        business_key=code,
                        delivery_snapshot=snapshot,
                        expires_at=values["expires_at"],
                        scope=scope,
                        exchange_id=row.id,
                    ),
                )
            else:
                await self.outbox.check_scope(
                    session,
                    target=row.target,
                    operation=OPERATION,
                    operation_id=row.command_code,
                    scope=scope,
                )
        return await self._view(session, row)

    @staticmethod
    async def _view(session: AsyncSession, row: EcsCommand) -> CommandView:
        from app.models import ReliableMessage

        message_id = await session.scalar(
            select(ReliableMessage.id).where(
                ReliableMessage.target == row.target,
                ReliableMessage.operation == OPERATION,
                ReliableMessage.operation_id == row.command_code,
            )
        )
        result = None
        if row.applied_result_id:
            evidence = await session.get(
                EcsResultEvidence, (row.command_code, row.applied_result_id)
            )
            result = evidence.effective_payload
        return CommandView(
            row.command_code,
            row.status,
            row.delivery_status,
            row.ack_record_id is not None,
            result,
            row.hold_reason,
            row.needs_reconciliation,
            message_id=message_id,
            task_type=row.task_type,
            device_code=row.device_code,
            applied_result_id=row.applied_result_id,
        )

    async def get_command(
        self,
        session: AsyncSession,
        *,
        owner: CommandOwner,
        command_code: str,
        for_update: bool = False,
    ) -> CommandView | None:
        from .results import get_command

        return await get_command(
            session, owner_domain=owner.domain, command_code=command_code, for_update=for_update
        )

    async def is_delivery_proven_unaccepted(
        self, session: AsyncSession, *, owner: CommandOwner, command_code: str
    ) -> bool:
        from .results import is_delivery_proven_unaccepted

        return await is_delivery_proven_unaccepted(
            session, owner_domain=owner.domain, command_code=command_code
        )

    async def get_by_call(
        self, session: AsyncSession, *, owner: CommandOwner, call_key: str
    ) -> CommandView | None:
        model = EcsCommand
        query = select(model).where(
            model.owner_domain == owner.domain,
            model.call_key_digest == hashlib.sha256(call_key.encode()).hexdigest(),
        )
        row = await session.scalar(query)
        if row is not None and row.call_key != call_key:
            raise ValueError("business key digest collision")
        return await self._view(session, row) if row else None
