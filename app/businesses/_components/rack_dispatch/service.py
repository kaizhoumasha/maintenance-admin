"""Caller-transactional rack dispatch. Only original WMS/Transport ports grant progress."""

import json
import logging
from copy import deepcopy
from dataclasses import asdict, fields
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.businesses.runtime import Capabilities
from app.core.clock import unix_ms
from app.core.identifiers import uuid7
from app.diagnostics import log_exception
from app.integrations.wms_transport import (
    OPERATION as TRANSPORT_OPERATION,
)
from app.integrations.wms_transport import (
    AcceptanceBasis,
    Rack,
    RackPosition,
    TransportCaller,
    TransportTaskResult,
    Zone,
)
from app.integrations.wms_transport.results import get_retained_submission_rejection
from app.integrations.wms_transport.types import validate_face, validate_text
from app.models import WorkLine, WorkLinePosition
from app.reliable import ScopeRef
from app.transactions import retry_value

from .contracts import (
    ActionProgress,
    Coverage,
    DirectHandoff,
    FactRef,
    JobOrigin,
    PointDemand,
    PointRef,
    RackProgress,
    TaskAdmission,
)
from .models import RackAction, RackJob

AUTO_SOURCES = ("AUTO_INBOUND_SOURCE", "AUTO_OUTBOUND_RETURN", "AUTO_OUTBOUND_TARGET")
DEPART_SUBMISSION_EXPIRED = "DEPART_SUBMISSION_EXPIRED"
COARSE_SOURCES = ("COARSE_INCOMING", "COARSE_WMS_PRESENT")
XRAY_SOURCES = ("XRAY_RETURN",)
_XRAY_LATE_ARRIVAL_MOVES = (("ENTER", "CTU01"), ("ROTATE", "CTU02"))
ROLLER_SOURCES = ("ROLLER_ORDINARY", "ROLLER_DRAIN")
STRICT_SOURCES = (*AUTO_SOURCES, *COARSE_SOURCES, *XRAY_SOURCES)
TEMPLATES = {
    "COARSE_INCOMING": {"ENTER": "F01", "DEPART": "F01"},
    "COARSE_WMS_PRESENT": {"DEPART": "F01"},
    "MANUAL_RETURN": {"ENTER": "F01", "ROTATE": "CK04", "DEPART": "F01"},
    "MANUAL_TRANSFER": {"ENTER": "F01", "ROTATE": "CK04", "DEPART": "F01"},
    "ROLLER_ORDINARY": {"ENTER": "CTU01", "ROTATE": "CTU02", "DEPART": "CTU03"},
    "ROLLER_DRAIN": {"ENTER": "CTU01", "ROTATE": "CTU02", "DEPART": "CTU03"},
    "AUTO_INBOUND_SOURCE": {"ENTER": "F01", "DEPART": "F01"},
    "AUTO_OUTBOUND_RETURN": {"ENTER": "F01", "ROTATE": "CK04", "DEPART": "F01"},
    "AUTO_OUTBOUND_TARGET": {"ENTER": "F01", "ROTATE": "CK04", "DEPART": "F01"},
}


def _templates(job):
    if job.source_kind in XRAY_SOURCES:
        return (job.resources or {}).get("templates", {})
    return TEMPLATES[job.source_kind]


def _id():
    return str(uuid7())


def _point(code):
    return {"kind": "RACK_POSITION", "location_code": code}


def _withdrawn_xray_wait(action):
    return (
        action.kind == "DEPARTURE_DECIDE"
        and action.phase == "WAIT"
        and (action.basis or {}).get("xray_demand_withdrawn_at_ms") is not None
    )


def _caller(row):
    return TransportCaller(**row.caller) if row.caller else None


def _project(cls, row, **overrides):
    return cls(
        **{
            f.name: overrides[f.name] if f.name in overrides else deepcopy(getattr(row, f.name))
            for f in fields(cls)
        }
    )


def _snapshot(job, actions):
    origin = _project(JobOrigin, job, cycle_id=job.original_cycle_id, caller=_caller(job))
    return _project(
        RackProgress,
        job,
        origin=origin,
        actions=tuple(_project(ActionProgress, a, caller=_caller(a)) for a in actions),
    )


def _parts(value):
    return isinstance(value, tuple) and bool(value) and all(isinstance(v, str) and v for v in value)


def _json(value):
    return json.loads(json.dumps(value))


def _fact(value):
    return (
        isinstance(value, FactRef)
        and isinstance(value.kind, str)
        and bool(value.kind)
        and _parts(value.key)
        and _parts(value.version)
    )


def _covered(value, scope):
    return (
        isinstance(value, Coverage)
        and isinstance(value.collection, str)
        and bool(value.collection)
        and _parts(value.scope)
        and value.scope[: len(scope)] == scope
        and _fact(value.anchor)
        and isinstance(value.rows, tuple)
        and all(_fact(row) for row in value.rows)
    )


def _at_point(value, job):
    if not job.point:
        return False
    point = PointRef(job.owner_domain, job.work_line_id, job.id, job.rack_id, job.point)
    scope = (job.owner_domain, str(job.work_line_id), job.id, job.rack_id, job.point)
    return (
        isinstance(value, (PointDemand, DirectHandoff))
        and value.point == point
        and isinstance(value.coverage, tuple)
        and bool(value.coverage)
        and all(_covered(c, scope) for c in value.coverage)
    )


def _close(job, state, reason, basis, now_ms):
    job.state, job.pending = state, False
    job.closure_reason, job.closure_basis = reason, _json(basis)
    job.completed_at_ms, job.review_reason = now_ms, None


def _late_ctu_arrival(action):
    return bool(
        action.position_observation and action.position_observation.get("arrival_receipt_id")
    )


def _xray_cancelled_move():
    return (
        RackJob.source_kind.in_(XRAY_SOURCES)
        & (RackJob.state == "NOT_ARRIVED")
        & tuple_(RackAction.kind, RackAction.template).in_(_XRAY_LATE_ARRIVAL_MOVES)
        & (RackAction.outcome["status"].as_string() == "CANCELLED")
    )


def _late_xray_arrival(job: RackJob, action: RackAction, result: TransportTaskResult) -> bool:
    proof = job.closure_basis or {}
    return (
        (action.kind, action.template) in _XRAY_LATE_ARRIVAL_MOVES
        and job.current_action_id == action.id
        and proof.get("action_id") == action.id
        and result.closure == "CLOSED"
        and not result.has_pending_outcome
        and result.outcome == action.outcome == proof.get("outcome")
        and (result.position_observation or {}).get("arrival_receipt_id") is not None
    )


def _submission_blocker(action, result):
    if (
        action.template not in ("CTU02", "CTU03")
        or result is None
        or result.outcome is not None
        or result.has_submission_acceptance
        or result.submission_message_id != action.submit_message_id
        or result.submission_target != action.submit_target
    ):
        return None
    if (
        result.submission_delivery_uncertain
        or result.closure_reason == "DELIVERY_OR_RESULT_UNCERTAIN"
    ):
        return "SUBMISSION_UNCERTAIN"
    if result.closure_reason == "SUBMIT_REJECTION":
        return "SUBMIT_REJECTION"
    return None


def _ctu_task_stopped(job):
    return (
        job.source_kind in ROLLER_SOURCES
        and job.state == "CLOSED_BY_SCOPE"
        and job.scope_kind == "TASK"
        and (job.closure_basis or {}).get("reason") in ("TASK_CANCELLED", "TASK_COMPLETED")
    )


class RackDispatch:
    def __init__(
        self,
        owner_domain: str,
        capabilities: Capabilities,
        *,
        task_admission: TaskAdmission | None = None,
    ):
        self.owner_domain = owner_domain
        self.capabilities = capabilities
        self.task_admission = task_admission

    @property
    def _jobs(self):
        return (
            select(RackJob)
            .where(RackJob.owner_domain == self.owner_domain)
            .execution_options(populate_existing=True)
        )

    async def _job(self, session, job_id, *, lock=False):
        query = self._jobs.where(RackJob.id == job_id)
        if lock:
            query = query.with_for_update()
        return await session.scalar(query)

    async def lock_jobs(self, session: AsyncSession, *, job_ids: tuple[str, ...]) -> None:
        await session.execute(
            self._jobs.where(RackJob.id.in_(job_ids)).order_by(RackJob.id).with_for_update()
        )

    async def lock_actions(self, session: AsyncSession, *, job_ids: tuple[str, ...]) -> None:
        await session.execute(
            select(RackAction.id)
            .where(
                RackAction.owner_domain == self.owner_domain,
                RackAction.job_id.in_(job_ids),
            )
            .order_by(RackAction.id)
            .with_for_update()
        )

    async def note_facts_changed(self, session: AsyncSession, *, job_ids: tuple[str, ...]) -> None:
        """Called after locking the original jobs and admitting a new host fact."""
        await session.execute(
            update(RackJob)
            .where(
                RackJob.owner_domain == self.owner_domain, RackJob.id.in_(job_ids), RackJob.pending
            )
            .values(facts_revision=RackJob.facts_revision + 1)
        )

    async def _actions(self, session, job, *, lock=False):
        query = (
            select(RackAction)
            .where(RackAction.job_id == job.id, RackAction.owner_domain == self.owner_domain)
            .execution_options(populate_existing=True)
        )
        if lock:
            query = query.order_by(RackAction.id).with_for_update()
        return sorted(await session.scalars(query), key=lambda row: row.ordinal)

    async def register(
        self, session: AsyncSession, origin: JobOrigin, *, scope: ScopeRef | None = None
    ) -> str:
        identity = dict(
            owner_domain=self.owner_domain,
            work_line_id=origin.work_line_id,
            source_kind=origin.source_kind,
            source_ref=origin.source_ref,
            rack_id=origin.rack_id,
        )
        if not all(identity.values()) or not origin.cycle_id:
            raise ValueError("incomplete rack origin")
        if origin.source_kind not in TEMPLATES and origin.source_kind not in XRAY_SOURCES:
            raise ValueError("unsupported rack source")
        if origin.source_kind in COARSE_SOURCES:
            if not (
                self.owner_domain == "coarse_sorting"
                and origin.workline_code
                and origin.point
                and isinstance(origin.caller, TransportCaller)
                and isinstance(origin.resources, dict)
                and origin.resources
                and origin.caller == TransportCaller(origin.workline_code, origin.point)
                and origin.task_id is None
            ):
                raise ValueError("incomplete coarse rack origin")
            if origin.source_kind == "COARSE_INCOMING":
                if origin.initial_face is not None:
                    validate_face(origin.initial_face)
            elif origin.initial_face is not None:
                raise ValueError("WMS presence cannot infer a face")
        if origin.source_kind in AUTO_SOURCES:
            if origin.initial_face is not None:
                validate_face(origin.initial_face)
            if not (
                self.owner_domain == "smt_auto"
                and origin.task_id
                and origin.workline_code
                and origin.point
                and isinstance(origin.caller, TransportCaller)
                and isinstance(origin.resources, dict)
                and origin.resources
                and (
                    (origin.initial_face is None)
                    if origin.source_kind == "AUTO_INBOUND_SOURCE"
                    else origin.initial_face is not None
                )
            ):
                raise ValueError("incomplete AUTO rack origin")
        if origin.source_kind in XRAY_SOURCES:
            resources = origin.resources
            if not (
                self.owner_domain == "xray"
                and origin.workline_code
                and origin.point
                and origin.caller == TransportCaller(str(origin.work_line_id), origin.point)
                and origin.task_id is None
                and isinstance(origin.initial_face, str)
                and origin.initial_face
                and isinstance(resources, dict)
                and resources.get("positions") == {"RETURN_RACK": origin.point}
                and isinstance(resources.get("templates"), dict)
                and set(resources["templates"]) == {"ENTER", "ROTATE", "DEPART"}
                and resources["templates"]["DEPART"] in ("F01", "CTU03")
            ):
                raise ValueError("incomplete X-Ray rack origin")
            for template in resources["templates"].values():
                validate_text(template)
        if scope is not None and scope.owner_domain != self.owner_domain:
            raise ValueError("rack scope owner mismatch")
        values = asdict(origin)
        tags = dict(
            scope_owner=scope.owner_domain if scope else None,
            scope_kind=scope.kind if scope else None,
            scope_id=scope.scope_id if scope else None,
        )
        del values["cycle_id"]
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        await session.execute(
            insert(RackJob)
            .values(
                **values,
                **tags,
                id=origin.cycle_id,
                original_cycle_id=origin.cycle_id,
                owner_domain=self.owner_domain,
            )
            .on_conflict_do_nothing(index_elements=list(identity))
        )
        job = (
            await session.scalars(
                self._jobs.filter_by(**identity)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).one()
        if any(getattr(job, key) != value for key, value in tags.items()):
            raise ValueError("original rack scope cannot change")
        if origin.source_kind in STRICT_SOURCES and any(
            getattr(job, key) != value for key, value in values.items()
        ):
            raise ValueError("original rack origin cannot change")
        # A drain candidate can acquire its original approved resources exactly once.
        if (
            job.state == "ACTIVE"
            and job.resources is None
            and origin.resources is not None
            and origin.caller
            and origin.workline_code
            and origin.point
            and job.task_id == origin.task_id
            and all(
                getattr(job, k) in (None, values[k])
                for k in ("caller", "workline_code", "point", "initial_face")
            )
        ):
            for k in ("resources", "caller", "workline_code", "point", "initial_face"):
                setattr(job, k, values[k])
        if job.task_id and job.point and job.resources is not None and job.admission_order is None:
            maximum = await session.scalar(
                select(func.max(RackJob.admission_order)).where(
                    RackJob.work_line_id == job.work_line_id,
                    RackJob.task_id == job.task_id,
                    RackJob.point == job.point,
                )
            )
            job.admission_order = (maximum or 0) + 1
            await session.flush()
        return job.id

    async def close_scope(self, session, scope: ScopeRef, *, reason: str, ctu_box_moves=None):
        if scope.owner_domain != self.owner_domain:
            raise ValueError("rack scope owner mismatch")
        jobs = list(
            await session.scalars(
                self._jobs.where(
                    RackJob.scope_owner == scope.owner_domain,
                    RackJob.scope_kind == scope.kind,
                    RackJob.scope_id == scope.scope_id,
                    RackJob.pending.is_(True),
                )
                .order_by(RackJob.id)
                .with_for_update()
            )
        )
        for job in jobs:
            job.state = "CLOSED_BY_SCOPE"
            if job.closure_reason != "CLOSED_BY_SCOPE":
                job.closure_reason = "CLOSED_BY_SCOPE"
                job.closure_basis = dict(
                    reason=reason, scope_kind=scope.kind, scope_id=scope.scope_id
                )
            if _ctu_task_stopped(job) and ctu_box_moves is not None:
                job.closure_basis = {
                    "ctu_box_moves": sorted(ctu_box_moves.get(job.id, ())),
                    **job.closure_basis,
                }
            actions = await self._actions(session, job, lock=True)
            await self._release_unused_scope(session, job, actions, unix_ms(datetime.now(UTC)))
        await session.flush()

    async def get_point_preparations(
        self,
        session,
        *,
        work_line_id: int,
        point: str,
        source_kinds: tuple[str, ...] = ROLLER_SOURCES,
    ):
        jobs = await self.jobs(
            session,
            work_line_id=work_line_id,
            source_kinds=source_kinds,
            pending=True,
            point=point,
        )
        eligible = []
        if await self.has_position_conflict(session, point=point):
            return ()
        latest_cycle = (
            await self._latest_ctu_arrival(session, work_line_id, point)
            if any(job.origin.source_kind in ROLLER_SOURCES for job in jobs)
            else None
        )
        for job in jobs:
            if (
                job.state != "ACTIVE"
                or job.review_reason
                or job.origin.point != point
                or not job.actions
                or (
                    job.origin.source_kind in ROLLER_SOURCES
                    and latest_cycle is not None
                    and latest_cycle != job.origin.cycle_id
                )
            ):
                continue
            actions = tuple(a for a in job.actions if not _withdrawn_xray_wait(a))
            if not actions:
                continue
            action = actions[-1]
            if (
                action.id != job.current_action_id
                or action.id != job.position_action_id
                or action.kind not in ("ENTER", "ROTATE")
                or action.phase != "APPLIED"
                or not action.outcome
                or action.outcome.get("status") != "SUCCEEDED"
                or action.target_face != job.actual_face
                or action.actual_face != job.actual_face
                or action.target != _point(point)
                or job.actual_position != action.target
                or action.actual_position != action.target
                or action.position_revision != action.outcome_revision
            ):
                continue
            valid = True
            for original in actions:
                result = await self.final_result(session, job_id=job.id, action_id=original.id)
                if (
                    original.phase != "APPLIED"
                    or not result
                    or result.closure != "CLOSED"
                    or result.has_pending_outcome
                    or result.outcome_revision != original.outcome_revision
                    or result.outcome != original.outcome
                    or result.position_observation != original.position_observation
                    or (job.origin.source_kind in XRAY_SOURCES and not result.arrival_face_reported)
                ):
                    valid = False
                    break
            if valid:
                eligible.append(job)
        return tuple(eligible)

    async def progress(self, session: AsyncSession, *, job_id: str) -> RackProgress | None:
        job = await self._job(session, job_id)
        return _snapshot(job, await self._actions(session, job)) if job else None

    async def jobs(
        self,
        session: AsyncSession,
        *,
        work_line_id: int,
        source_kinds: tuple[str, ...],
        task_id: str | None = None,
        source_ref: str | None = None,
        pending: bool | None = None,
        point: str | None = None,
    ) -> tuple[RackProgress, ...]:
        query = self._jobs.where(
            RackJob.work_line_id == work_line_id, RackJob.source_kind.in_(source_kinds)
        )
        if point is not None:
            query = query.where(RackJob.point == point)
        if source_ref is not None:
            query = query.where(RackJob.source_ref == source_ref)
        if task_id is not None:
            query = query.where(RackJob.task_id == task_id)
        if pending is not None:
            query = query.where(RackJob.pending == pending)
        rows = await session.execute(
            query.add_columns(RackAction)
            .outerjoin(RackAction, RackAction.job_id == RackJob.id)
            .order_by(RackJob.id, RackAction.ordinal)
        )
        grouped = {}
        for job, action in rows:
            _, actions = grouped.setdefault(job.id, (job, []))
            if action is not None:
                actions.append(action)
        return tuple(_snapshot(job, actions) for job, actions in grouped.values())

    async def has_receiving_rack(
        self, session: AsyncSession, *, work_line_id: int, point: str
    ) -> bool:
        jobs = await self.jobs(
            session,
            work_line_id=work_line_id,
            point=point,
            source_kinds=ROLLER_SOURCES,
            pending=True,
        )
        if not jobs:
            return False
        if await self.get_point_preparations(session, work_line_id=work_line_id, point=point):
            return True
        for job in jobs:
            if not job.actions:
                continue
            action = job.actions[-1]
            if action.template not in ("CTU01", "CTU02") or not action.transport_task_id:
                continue
            result = await self.final_result(session, job_id=job.id, action_id=action.id)
            if result is None or result.closure != "CLOSED":
                return True
            if action.phase != "APPLIED" and (
                (result.outcome or {}).get("status") == "SUCCEEDED"
                or (result.position_observation or {}).get("arrival_receipt_id")
            ):
                return True
        return False

    async def _work_pending(self, session):
        transport = self.capabilities.transport
        if transport is None:
            return RackJob.pending
        cycles = await transport.late_rack_arrival_cycles(session)
        if not cycles:
            return RackJob.pending
        return or_(
            RackJob.pending,
            select(RackAction.id)
            .where(
                RackJob.owner_domain == self.owner_domain,
                RackJob.original_cycle_id.in_(cycles),
                or_(
                    RackJob.source_kind.in_(ROLLER_SOURCES)
                    & or_(
                        RackJob.state == "NOT_ARRIVED",
                        (RackJob.state == "CLOSED_BY_SCOPE")
                        & (RackJob.scope_kind == "TASK")
                        & (
                            RackJob.closure_basis["reason"]
                            .as_string()
                            .in_(("TASK_CANCELLED", "TASK_COMPLETED"))
                        ),
                    ),
                    _xray_cancelled_move(),
                ),
                RackAction.job_id == RackJob.id,
                RackAction.id == RackJob.current_action_id,
                RackAction.template.in_(("CTU01", "CTU02")),
                RackAction.position_observation["arrival_receipt_id"].as_integer().is_(None),
            )
            .exists(),
        )

    async def _pending_ids(self, session, kinds):
        return select(RackJob.id).where(
            RackJob.owner_domain == self.owner_domain,
            await self._work_pending(session)
            if set(kinds).intersection((*ROLLER_SOURCES, *XRAY_SOURCES))
            else RackJob.pending,
            RackJob.source_kind.in_(kinds),
        )

    async def pending_upper_id(
        self, session: AsyncSession, *, source_kinds: tuple[str, ...]
    ) -> str | None:
        query = await self._pending_ids(session, source_kinds)
        return await session.scalar(query.order_by(RackJob.id.desc()).limit(1))

    async def pending_snapshot_ids(
        self,
        session: AsyncSession,
        *,
        source_kinds: tuple[str, ...],
        after_id: str | None = None,
        limit: int = 1000,
    ) -> tuple[str, ...]:
        query = (await self._pending_ids(session, source_kinds)).order_by(RackJob.id)
        if after_id is not None:
            query = query.where(RackJob.id > after_id)
        query = query.limit(limit)
        return tuple(await session.scalars(query))

    async def runnable_auto_ids(self, session: AsyncSession, *, after_id=None, limit=1000):
        """Keep pending responsibility visible even when only a new ACK can advance it."""
        query = (await self._pending_ids(session, AUTO_SOURCES)).add_columns(RackJob.review_reason)
        query = query.order_by(RackJob.id).limit(limit)
        while True:
            page = query.where(RackJob.id > after_id) if after_id is not None else query
            rows = (await session.execute(page)).all()
            runnable = []
            for job_id, reason in rows:
                if reason == DEPART_SUBMISSION_EXPIRED and await self._still_expired(
                    session, job_id
                ):
                    continue
                runnable.append(job_id)
            if runnable or not rows or len(rows) < limit:
                return tuple(runnable)
            after_id = rows[-1].id

    async def _still_expired(self, session, job_id):
        job = await self._job(session, job_id)
        actions = await self._actions(session, job)
        if not actions or self._departure_intent_error(job, actions):
            return False
        try:
            submission = await self._read_submission(session, actions[-1])
            return await self._expired_auto_departure(session, job, actions[-1], submission)
        except Exception as error:
            # An inconclusive read must not suppress this job or starve the rest of the page.
            log_exception(
                logging.getLogger(__name__),
                "Rack submission recheck failed",
                error,
                component="rack_dispatch",
                phase="recheck",
                context={"request_id": job_id},
            )
            return False

    async def pending_ids(
        self,
        session: AsyncSession,
        *,
        source_kinds: tuple[str, ...],
        after_id: str | None,
        upper_id: str | None,
        limit: int,
    ) -> tuple[str, ...]:
        if limit < 1 or upper_id is None:
            return ()
        query = (await self._pending_ids(session, source_kinds)).where(RackJob.id <= upper_id)
        if after_id is not None:
            query = query.where(RackJob.id > after_id)
        return tuple(await session.scalars(query.order_by(RackJob.id).limit(limit)))

    async def handed_off_position_sources(
        self, session, *, point: str, source_versions: dict[str, int]
    ) -> frozenset[str]:
        if not source_versions:
            return frozenset()
        rows = await session.execute(
            select(RackAction, RackJob)
            .join(RackJob, RackJob.id == RackAction.job_id)
            .where(
                RackAction.id.in_(source_versions),
                RackJob.owner_domain == self.owner_domain,
                RackJob.point == point,
                RackJob.pending.is_(False),
                RackJob.closure_reason.in_(("DEPARTURE_ACK", "CLOSED_BY_SCOPE")),
            )
        )
        handed_off = set()
        for source, job in rows:
            proof = job.closure_basis or {}
            if job.closure_reason == "CLOSED_BY_SCOPE":
                proof = proof.get("responsibility_release") or {}
                if (
                    proof.get("kind") != "DEPARTURE_ACK"
                    or proof.get("completed_at_ms") != job.completed_at_ms
                ):
                    continue
            actions = await self._actions(session, job)
            departure = next((a for a in actions if a.id == job.current_action_id), None)
            ready = next(
                (a for a in actions if departure and a.id == departure.previous_action_id), None
            )
            try:
                stored = proof["acceptance_basis"]
                basis = AcceptanceBasis(**{**stored, "caller": TransportCaller(**stored["caller"])})
                destination = ready.decision["rack_destination"]
                valid = (
                    departure.kind == "DEPART"
                    and departure.phase == "ACCEPTED"
                    and departure.completion_rule == "ACCEPTED_DEPARTURE"
                    and departure.id == proof.get("action_id")
                    and departure.acceptance_basis == stored
                    and departure.accepted_at_ms == basis.accepted_at
                    and ready.kind == "DEPARTURE_DECIDE"
                    and ready.phase == "READY"
                    and departure.source == _point(point)
                    and departure.target_face is None
                    and departure.target
                    == {"kind": destination["type"], "location_code": destination["location_code"]}
                    and departure.caller == job.caller
                    and self._matches_acceptance(job, departure, basis)
                )
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
            if (
                valid
                and job.completed_at_ms is not None
                and source.kind in ("ENTER", "ROTATE")
                and source.actual_position == _point(point)
                and source.position_revision == source_versions[source.id]
            ):
                handed_off.add(source.id)
        return frozenset(handed_off)

    async def has_position_conflict(
        self,
        session: AsyncSession,
        *,
        point: str,
        lock_xray_arrivals: bool = False,
        ignore_task_id: str | None = None,
    ) -> bool:
        # Read the transport evidence first so projecting it cannot hide the conflict between reads.
        if self.owner_domain == "xray":
            if await self._has_late_xray_arrival(session, point, lock=lock_xray_arrivals):
                return True
            latest = await self._latest_point_action(session, point, position_evidence_only=True)
            if latest is not None:
                job, action = latest
                if job.closure_reason == "RACK_ALREADY_IN_STORAGE" and action.kind == "DEPART":
                    if lock_xray_arrivals:
                        await self.capabilities.transport.lock_position_evidence(
                            session,
                            transport_task_ids=(action.transport_task_id,),
                            original_owner=job.owner_domain,
                        )
                    if not await self._storage_release_still_valid(session, job, action):
                        return True
        return await self._position_conflict(session, point, ignore_task_id=ignore_task_id)

    async def _has_late_xray_arrival(
        self, session: AsyncSession, point: str, *, lock: bool = False
    ) -> bool:
        candidates = (
            select(RackJob, RackAction)
            .join(RackAction, RackAction.job_id == RackJob.id)
            .where(
                RackJob.owner_domain == self.owner_domain,
                RackJob.point == point,
                RackJob.current_action_id == RackAction.id,
                RackAction.transport_task_id.is_not(None),
                _xray_cancelled_move(),
            )
        )
        rows = (await session.execute(candidates)).all()
        if not rows:
            return False
        transport = self.capabilities.transport
        if lock:
            # A callback committed after our snapshot forces a SERIALIZABLE retry here.
            await transport.lock_position_evidence(
                session, transport_task_ids=tuple(action.transport_task_id for _, action in rows)
            )
        cycles = set(await transport.late_rack_arrival_cycles(session))
        for job, action in rows:
            if job.original_cycle_id not in cycles:
                continue
            result = await self._result(session, job, action)
            if result and _late_xray_arrival(job, action, result):
                return True
        return False

    async def _latest_ctu_arrival(self, session, work_line_id, point, *, after_receipt_id=None):
        return await self.capabilities.transport.latest_rack_arrival_cycle(
            session,
            workline_id=str(work_line_id),
            point=point,
            templates=("CTU01", "CTU02"),
            after_receipt_id=after_receipt_id,
        )

    async def point_vacant_for_entry(
        self,
        session: AsyncSession,
        *,
        point: str,
        rack_id: str,
        exclude_job_id=None,
        ignore_task_id: str | None = None,
        allow_unobserved=False,
    ) -> bool:
        """An accepted departure alone does not prove the point is empty."""
        occupied = select(RackJob.id).where(
            RackJob.pending,
            or_(
                RackJob.point == point,
                RackJob.actual_position["location_code"].as_string() == point,
            ),
        )
        if exclude_job_id is not None:
            occupied = occupied.where(RackJob.id != exclude_job_id)
        if ignore_task_id is not None:
            occupied = occupied.where(
                or_(RackJob.task_id.is_(None), RackJob.task_id == ignore_task_id)
            )
        if (
            await session.scalar(occupied.limit(1))
            or await self.has_position_conflict(session, point=point, ignore_task_id=ignore_task_id)
            or await self.has_conflicting_responsibility(
                session,
                point=point,
                rack_id=rack_id,
                exclude_job_id=exclude_job_id,
                ignore_task_id=ignore_task_id,
            )
        ):
            return False
        original = await self._latest_point_action(session, point, ignore_task_id=ignore_task_id)
        if original is None:
            return allow_unobserved
        job, action = original
        if (
            job.state != "COMPLETED"
            or job.current_action_id != action.id
            or action.kind != "DEPART"
            or action.source != _point(point)
        ):
            return False
        if job.closure_reason == "RACK_ALREADY_IN_STORAGE":
            return await self._storage_release_still_valid(session, job, action)
        if action.phase != "ACCEPTED":
            return False
        result = await self._result(session, job, action)
        if not result or not result.outcome or result.has_pending_outcome:
            return False
        observation = result.position_observation
        physical = (
            observation
            if observation and observation["outcome_revision"] > result.outcome["outcome_revision"]
            else result.outcome
        )
        location = physical.get("final_position")
        return bool(
            not physical.get("position_unknown")
            and location
            and location.get("location_code") != point
        )

    async def _latest_point_action(
        self, session, point, *, position_evidence_only=False, ignore_task_id=None
    ):
        query = (
            select(RackJob, RackAction)
            .join(RackAction, RackAction.job_id == RackJob.id)
            .where(RackJob.point == point, RackAction.kind.in_(("ENTER", "ROTATE", "DEPART")))
        )
        if position_evidence_only:
            query = query.where(
                RackAction.transport_task_id.is_not(None),
                or_(RackAction.kind == "DEPART", RackAction.phase == "APPLIED"),
            )
        if ignore_task_id is not None:
            query = query.where(or_(RackJob.task_id.is_(None), RackJob.task_id == ignore_task_id))
        return (await session.execute(query.order_by(RackAction.id.desc()).limit(1))).one_or_none()

    async def _storage_release_still_valid(self, session, job, action):
        result = await self._result(session, job, action)
        proof = self._storage_rejection_proof(job, action, result, retained=job.closure_basis)
        return proof is not None and proof == job.closure_basis

    async def _position_conflict(
        self,
        session,
        point,
        *,
        exclude_job_id=None,
        unsent_action_id=None,
        ignore_task_id: str | None = None,
    ):
        unconsumed = RackAction.basis["unconsumed_locations"][point].as_integer() > func.coalesce(
            RackAction.outcome_revision, 0
        )
        query = (
            select(RackJob, RackAction, unconsumed)
            .outerjoin(
                RackAction,
                (RackAction.job_id == RackJob.id)
                & (
                    unconsumed
                    | (
                        (RackAction.phase == "REVIEW")
                        & (RackAction.actual_position["location_code"].as_string() == point)
                    )
                ),
            )
            .where(
                RackJob.pending,
                RackAction.id.is_not(None)
                | (
                    ((RackJob.point != point) | (RackJob.review_reason == "POSITION_CONFLICT"))
                    & (RackJob.actual_position["location_code"].as_string() == point)
                ),
            )
        )
        if exclude_job_id is not None:
            query = query.where(RackJob.id != exclude_job_id)
        if ignore_task_id is not None:
            query = query.where(or_(RackJob.task_id.is_(None), RackJob.task_id == ignore_task_id))
        for job, action, unresolved in await session.execute(query):
            observation = action.position_observation or {} if action is not None else {}
            receipt = observation.get("observation_receipt_id")
            if (
                action is None
                or unresolved
                or job.owner_domain != self.owner_domain
                or job.source_kind not in ROLLER_SOURCES
                or job.point != point
                or job.position_action_id != action.id
                or action.template not in ("CTU01", "CTU02")
                or observation.get("final_position") != action.target
                or type(receipt) is not int
            ):
                return True
            latest = await self._latest_ctu_arrival(
                session, job.work_line_id, point, after_receipt_id=receipt
            )
            if latest is None or latest == job.original_cycle_id:
                return True
        claims = (
            await session.execute(
                select(
                    RackJob.owner_domain,
                    RackJob.work_line_id,
                    RackJob.source_kind,
                    RackAction.id,
                    RackAction.template,
                    RackAction.phase,
                )
                .outerjoin(RackAction, RackAction.id == RackJob.current_action_id)
                .where(
                    RackJob.pending,
                    RackJob.position_action_id.is_not(None),
                    RackJob.actual_position["location_code"].as_string() == point,
                    or_(
                        ignore_task_id is None,
                        RackJob.task_id.is_(None),
                        RackJob.task_id == ignore_task_id,
                    ),
                )
            )
        ).all()
        if len(claims) < 2:
            return False
        line = claims[0].work_line_id
        if any(
            claim.owner_domain != self.owner_domain
            or claim.work_line_id != line
            or claim.source_kind not in ROLLER_SOURCES
            or (
                claim.id != unsent_action_id
                and claim.template in ("CTU02", "CTU03")
                and claim.phase == "REGISTERED"
            )
            for claim in claims
        ):
            return True
        return await self._latest_ctu_arrival(session, line, point) is None

    async def withdraw_unused(
        self, session: AsyncSession, *, job_id: str, source: Coverage
    ) -> bool:
        job = await self._job(session, job_id, lock=True)
        if not job or job.source_kind != "ROLLER_DRAIN":
            return False
        scope = (
            job.owner_domain,
            str(job.work_line_id),
            job.source_kind,
            job.source_ref,
            job.rack_id,
        )
        if not (
            _covered(source, scope)
            and source.scope == scope
            and source.collection == "unused_drain_candidate"
            and source.anchor.kind == "drain_decision"
            and source.anchor.key == ("DRAIN", job.source_ref)
            and not source.rows
        ):
            return False
        if job.state == "WITHDRAWN":
            return True
        if (
            job.state != "ACTIVE"
            or job.position_action_id
            or job.actual_position
            or await self._actions(session, job, lock=True)
        ):
            return False
        _close(job, "WITHDRAWN", "WITHDRAWN", asdict(source), unix_ms(datetime.now(UTC)))
        return True

    @staticmethod
    def has_external_responsibility(job, actions):
        if job.actual_position or job.position_action_id:
            return True
        return any(
            a.transport_task_id
            or not (
                a.kind == "ENTER"
                and a.phase == "REGISTERED"
                and (a.basis or {}).get("registration_at_cutover") == "LOCAL_ONLY"
            )
            for a in actions
        )

    @staticmethod
    async def has_conflicting_responsibility(
        session: AsyncSession,
        *,
        point: str,
        rack_id: str,
        exclude_job_id: str | None = None,
        ignore_task_id: str | None = None,
    ) -> bool:
        query = (
            select(RackJob, RackAction)
            .outerjoin(
                RackAction,
                (RackAction.job_id == RackJob.id)
                & (RackAction.owner_domain == RackJob.owner_domain),
            )
            .where(RackJob.pending, or_(RackJob.point == point, RackJob.rack_id == rack_id))
            .execution_options(populate_existing=True)
        )
        if exclude_job_id is not None:
            query = query.where(RackJob.id != exclude_job_id)
        if ignore_task_id is not None:
            query = query.where(or_(RackJob.task_id.is_(None), RackJob.task_id == ignore_task_id))
        return any(
            RackDispatch.has_external_responsibility(job, (action,) if action is not None else ())
            for job, action in await session.execute(query)
        )

    async def admission_jobs(
        self, session, *, work_line_id, include_late_arrivals=False, task_id=None
    ):
        """All owners' original jobs; callers acquire this set before host/action locks."""
        pending = await self._work_pending(session) if include_late_arrivals else RackJob.pending
        if task_id is not None:
            # Line-scoped physical jobs and other owners remain shared.
            pending = pending & or_(
                RackJob.owner_domain != self.owner_domain,
                RackJob.task_id.is_(None),
                RackJob.task_id == task_id,
            )
        return tuple(
            await session.scalars(
                select(RackJob)
                .where(RackJob.work_line_id == work_line_id, pending)
                .order_by(RackJob.id)
                .execution_options(populate_existing=True)
            )
        )

    async def lock_admission_jobs(self, session, *, job_ids, nowait=False):
        await session.execute(
            select(RackJob.id)
            .where(RackJob.id.in_(job_ids))
            .order_by(RackJob.id)
            .with_for_update(nowait=nowait)
        )

    async def lock_admission_actions(self, session, *, job_ids, nowait=False):
        await session.execute(
            select(RackAction.id)
            .where(RackAction.job_id.in_(job_ids))
            .order_by(RackAction.id)
            .with_for_update(nowait=nowait)
        )

    async def authorize_queued_entry(self, session: AsyncSession, *, task) -> str | None:
        entry = (
            select(RackJob)
            .join(RackAction, RackAction.id == RackJob.current_action_id)
            .where(
                RackJob.owner_domain == self.owner_domain,
                RackJob.source_kind.in_(XRAY_SOURCES),
                RackJob.original_cycle_id == task.cycle_id,
                RackJob.state == "ACTIVE",
                RackJob.pending,
                RackAction.kind == "ENTER",
                RackAction.phase == "REGISTERED",
                RackAction.transport_task_id == task.transport_task_id,
                RackAction.submit_operation_id == task.operation_id,
            )
        )
        work_line_id = entry.with_only_columns(RackJob.work_line_id).scalar_subquery()
        line = await session.scalar(
            select(WorkLine.id).where(WorkLine.id == work_line_id).with_for_update(read=True)
        )
        job = await session.scalar(entry) if line is not None else None
        if job is None:
            return "RACK_ENTRY_EVIDENCE_MISSING"
        if not await self._entry_available(session, job):
            return "RACK_POSITION_CONFLICT"
        return None

    async def at_entry_capacity(self, session: AsyncSession, origin: JobOrigin) -> bool:
        """Prove saturation only. A free slot never grants permission to enter."""
        if (
            not origin.task_id
            or not self.task_admission
            or not await self.task_admission.allows_task_entry(
                session, work_line_id=origin.work_line_id, task_id=origin.task_id
            )
        ):
            return False
        # ENTER is unique per job. Superseded positions may no longer
        # occupy a slot, so they cannot establish a lower bound on occupancy.
        occupied = (
            select(func.count())
            .select_from(RackJob)
            .join(RackAction, RackAction.job_id == RackJob.id)
            .where(
                RackJob.owner_domain == self.owner_domain,
                RackJob.work_line_id == origin.work_line_id,
                RackJob.task_id == origin.task_id,
                RackJob.point == origin.point,
                RackJob.pending,
                RackJob.review_reason.is_distinct_from("POSITION_SUPERSEDED"),
                RackAction.kind == "ENTER",
                RackAction.transport_task_id.is_not(None),
            )
            .scalar_subquery()
        )
        return bool(
            await session.scalar(
                select(WorkLinePosition.capacity <= occupied).where(
                    WorkLinePosition.work_line_id == origin.work_line_id,
                    WorkLinePosition.position_code == origin.point,
                )
            )
        )

    async def _entry_available(self, session: AsyncSession, job: RackJob) -> bool:
        line = await session.get(WorkLine, job.work_line_id, populate_existing=True)
        config = await session.scalar(
            select(WorkLinePosition).where(
                WorkLinePosition.work_line_id == job.work_line_id,
                WorkLinePosition.position_code == job.point,
            )
        )
        if not line or not line.is_enabled or line.business_code != self.owner_domain or not config:
            return False
        if job.source_kind in XRAY_SOURCES:
            return (
                line.line_code == job.workline_code
                and line.position_bindings.get("RETURN_RACK") == job.point
                and not await self.has_conflicting_responsibility(
                    session, point=job.point, rack_id=job.rack_id, exclude_job_id=job.id
                )
                and not await self.has_position_conflict(
                    session, point=job.point, lock_xray_arrivals=True
                )
            )
        if job.source_kind in AUTO_SOURCES and job.workline_code != line.line_code:
            return False
        if job.source_kind in COARSE_SOURCES:
            if job.source_kind != "COARSE_INCOMING" or line.line_code != job.workline_code:
                return False
            others = await session.scalars(
                select(RackJob).where(
                    RackJob.pending,
                    RackJob.id != job.id,
                    or_(RackJob.point == job.point, RackJob.rack_id == job.rack_id),
                )
            )
            return not any(
                other.id != job.id
                and other.pending
                and (other.point == job.point or other.rack_id == job.rack_id)
                for other in others
            )
        drain = job.source_kind == "ROLLER_DRAIN"
        if drain != (job.task_id is None):
            return False
        if not drain and (
            not job.task_id
            or not self.task_admission
            or not await self.task_admission.allows_task_entry(
                session, work_line_id=job.work_line_id, task_id=job.task_id
            )
        ):
            return False
        rows = await session.execute(
            select(RackJob, RackAction)
            .outerjoin(RackAction, RackAction.job_id == RackJob.id)
            .where(
                RackJob.pending,
                RackJob.id != job.id,
                or_(RackJob.point == job.point, RackJob.rack_id == job.rack_id),
            )
            .order_by(RackJob.id, RackAction.ordinal)
        )
        grouped = {}
        for other, action in rows:
            _, actions = grouped.setdefault(other.id, (other, []))
            if action is not None:
                actions.append(action)
        occupied = 0
        for other, actions in grouped.values():
            if job.task_id is not None and other.task_id not in (None, job.task_id):
                continue
            external = self.has_external_responsibility(other, actions)
            if external and other.rack_id == job.rack_id:
                return False
            if other.point != job.point:
                continue
            if (
                job.source_kind in ROLLER_SOURCES
                and other.source_kind in ROLLER_SOURCES
                and other.owner_domain == job.owner_domain
                and other.work_line_id == job.work_line_id
                and other.review_reason == "POSITION_SUPERSEDED"
                and actions
                and (
                    actions[-1].kind == "DEPARTURE_DECIDE"
                    or (actions[-1].kind in ("ENTER", "ROTATE") and actions[-1].phase == "APPLIED")
                )
                and not await self._unclosed_ctu_box_moves(session, other)
            ):
                continue
            same = (
                other.work_line_id == job.work_line_id
                and other.owner_domain == job.owner_domain
                and other.task_id == job.task_id
            )
            if external and (drain or not same):
                return False
            if not same:
                continue
            bound = any(a.kind == "ENTER" and a.transport_task_id for a in actions)
            occupied += bool(bound)
            if (
                not drain
                and not bound
                and other.state == "ACTIVE"
                and not other.release_requested
                and other.admission_order is not None
                and job.admission_order is not None
                and other.admission_order < job.admission_order
            ):
                return False
        return drain or (
            job.admission_order is not None
            and (config.capacity is None or occupied < config.capacity)
        )

    async def prepare(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        kind: Literal["ENTER", "ROTATE"],
        source_ref: str,
        face: str | None,
    ) -> str | None:
        if kind not in ("ENTER", "ROTATE") or not source_ref or (kind == "ROTATE" and face is None):
            return None
        job = await self._job(session, job_id, lock=True)
        if not job or job.state == "CLOSED_BY_SCOPE":
            return None
        if kind not in _templates(job):
            return None
        if job.source_kind in STRICT_SOURCES and face is not None:
            try:
                validate_face(face)
            except ValueError:
                return None
        if job.source_kind in STRICT_SOURCES and (
            kind not in _templates(job) or (kind == "ENTER" and face != job.initial_face)
        ):
            return None
        actions = await self._actions(session, job, lock=True)
        target = _point(job.point)
        original = next((a for a in actions if a.kind == kind and a.source_ref == source_ref), None)
        if original:
            return (
                original.id
                if original.phase != "WITHDRAWN"
                and original.target == target
                and original.target_face == face
                else None
            )
        if (
            job.state != "ACTIVE"
            or job.release_requested
            or not job.point
            or not job.workline_code
            or not job.caller
            or job.resources is None
            or await self.has_position_conflict(
                session,
                point=job.point,
                ignore_task_id=job.task_id if job.task_id is not None else None,
            )
        ):
            return None
        if actions:
            last = next(a for a in reversed(actions) if not _withdrawn_xray_wait(a))
            applied = await self._applied(session, job, actions)
            if last.phase == "REGISTERED" and job.review_reason == "AWAITING_ORIGINAL_RESULT":
                return (
                    last.id
                    if (last.kind, last.target, last.target_face) == (kind, target, face)
                    and (
                        job.source_kind not in (*AUTO_SOURCES, *XRAY_SOURCES)
                        or last.source_ref == source_ref
                    )
                    else None
                )
            if kind != "ROTATE" or not applied:
                return None
            if (
                not last.outcome
                or last.outcome["status"] != "SUCCEEDED"
                or job.actual_position != target
            ):
                return None
        elif kind != "ENTER":
            return None
        if kind == "ENTER" and not await self._entry_available(session, job):
            return None
        action = await self._move(session, job, actions, kind, source_ref, target, face)
        return action.id

    async def _move(self, session, job, actions, kind, source_ref, target, face):
        template = _templates(job)[kind]
        source = (
            {"kind": "RACK", "location_code": job.rack_id} if kind == "ENTER" else _point(job.point)
        )
        ordinal = 1 + max((a.ordinal for a in actions), default=0)
        key = ("rack_move", job.id, ordinal, kind, source_ref, face, target.get("location_code"))
        action = RackAction(
            id=retry_value(session, (key, "action"), _id),
            job_id=job.id,
            owner_domain=job.owner_domain,
            work_line_id=job.work_line_id,
            ordinal=ordinal,
            kind=kind,
            source_ref=source_ref,
            completion_rule="ACCEPTED_DEPARTURE" if kind == "DEPART" else "APPLIED_RESULT",
            previous_action_id=next(
                (a.id for a in reversed(actions) if not _withdrawn_xray_wait(a)), None
            ),
            previous_decision_phase="READY" if kind == "DEPART" else None,
            phase="REGISTERED",
            caller=job.caller,
            source=source,
            target=target,
            target_face=face,
            template=template,
            client_request_id=retry_value(session, (key, "client"), _id),
        )
        await self._bind_move(session, job, action)
        job.current_action_id = action.id
        session.add(action)
        await session.flush()
        actions.append(action)
        return action

    @staticmethod
    def _auto_move_matches(job, action):
        return (
            action.kind in _templates(job)
            and action.template == _templates(job)[action.kind]
            and action.caller == job.caller
            and action.source
            == (
                {"kind": "RACK", "location_code": job.rack_id}
                if action.kind == "ENTER"
                else _point(job.point)
            )
            and (action.kind == "DEPART" or action.target == _point(job.point))
            and (action.kind != "ENTER" or action.target_face == job.initial_face)
        )

    async def _bind_move(self, session, job, action):
        if job.source_kind in STRICT_SOURCES and not self._auto_move_matches(job, action):
            raise ValueError("original rack move mismatch")
        caller = _caller(action)
        args = dict(
            client_request_id=action.client_request_id,
            caller=caller,
            rack_id=job.rack_id,
            cycle_id=job.original_cycle_id,
            rcs_template_id=action.template,
            target_face=action.target_face,
            scope=ScopeRef(job.scope_owner, job.scope_kind, job.scope_id)
            if job.scope_owner and not (_ctu_task_stopped(job) and action.kind == "DEPART")
            else None,
        )
        transport = self.capabilities.transport
        if action.kind == "ROTATE":
            handle = await transport.rotate_rack(
                session, **args, position=RackPosition(action.source["location_code"])
            )
        else:
            handle = await transport.move_rack(
                session,
                **args,
                source=(Rack if action.kind == "ENTER" else RackPosition)(
                    action.source["location_code"]
                ),
                target=(Zone if action.target["kind"] == "ZONE" else RackPosition)(
                    action.target["location_code"]
                ),
            )
        view = await transport.get_result(
            session,
            transport_task_id=handle.transport_task_id,
            client_request_id=handle.client_request_id,
            caller=caller,
        )
        if (
            view.availability != "FOUND"
            or view.owner_domain != job.owner_domain
            or view.cycle_id != job.original_cycle_id
            or not view.operation_id
            or not view.submission_message_id
            or not view.submission_target
        ):
            raise ValueError("registered transport identity unavailable")
        action.transport_task_id = handle.transport_task_id
        action.submit_operation_id = view.operation_id
        action.submit_message_id = view.submission_message_id
        action.submit_target = view.submission_target

    async def _result(self, session, job, action):
        if not action.transport_task_id or not action.client_request_id or not action.caller:
            return None
        caller = _caller(action)
        result = await self.capabilities.transport.get_result(
            session,
            transport_task_id=action.transport_task_id,
            client_request_id=action.client_request_id,
            caller=caller,
        )
        if (
            result.availability != "FOUND"
            or result.owner_domain != job.owner_domain
            or result.cycle_id != job.original_cycle_id
            or result.operation_id != action.submit_operation_id
            or result.client_request_id != action.client_request_id
            or result.transport_task_id != action.transport_task_id
            or result.workline_id != caller.workline_id
            or result.station_id != caller.station_id
            or result.kind != ("RACK_ROTATE" if action.kind == "ROTATE" else "RACK_MOVE")
        ):
            return None
        if job.source_kind in STRICT_SOURCES and (
            not self._auto_move_matches(job, action)
            or result.frozen
            != {
                "kind": "RACK_ROTATE" if action.kind == "ROTATE" else "RACK_MOVE",
                "rack_id": job.rack_id,
                "rcs_template_id": action.template,
                "source": action.source,
                "target": action.target,
                **({"target_face": action.target_face} if action.target_face is not None else {}),
            }
        ):
            return None
        return result

    async def final_result(
        self, session: AsyncSession, *, job_id: str, action_id: str
    ) -> TransportTaskResult | None:
        job = await self._job(session, job_id)
        if job:
            action = await session.scalar(
                select(RackAction).where(RackAction.id == action_id, RackAction.job_id == job_id)
            )
            if action:
                return await self._result(session, job, action)
        return None

    @staticmethod
    def _matches_entry(job, action, result):
        return (
            action.kind == "ENTER"
            and action.source == {"kind": "RACK", "location_code": job.rack_id}
            and action.target == _point(job.point)
            and action.caller == job.caller
            and action.template == _templates(job)["ENTER"]
            and result.frozen
            == {
                "kind": "RACK_MOVE",
                "rack_id": job.rack_id,
                "rcs_template_id": action.template,
                "source": action.source,
                "target": action.target,
                **(
                    {}
                    if job.source_kind in STRICT_SOURCES and action.target_face is None
                    else {"target_face": action.target_face}
                ),
            }
        )

    async def _submission_rejection(
        self,
        session,
        job,
        actions,
        demand,
        handoff,
        *,
        allow_confirmed_cancelled_rejection=False,
    ):
        if (
            len(actions) != 1
            or actions[0].kind != "ENTER"
            or job.actual_position
            or job.position_action_id
        ):
            return False
        if job.state != "CLOSED_BY_SCOPE" and not (
            _at_point(demand, job)
            and demand.state in ("NONE", "CONTINUE")
            and _at_point(handoff, job)
            and handoff.state == "CLEAR"
        ):
            return False
        action = actions[0]
        result = await self._result(session, job, action)
        retained_rejection = None
        if allow_confirmed_cancelled_rejection and result:
            retained_rejection = await self.retained_uncertain_rejection(session, action, result)
        confirmed_rejection = (
            result and result.closure == "CLOSED" and result.closure_reason == "SUBMIT_REJECTION"
        )
        cancelled_rejection = retained_rejection is not None or (
            allow_confirmed_cancelled_rejection
            and result
            and result.submission_response_state == "VALID"
            and result.submission_http_status in (409, 422)
            and result.submission_delivery_uncertain is True
        )
        if not (
            result
            and self._matches_entry(job, action, result)
            and (confirmed_rejection or cancelled_rejection)
            and result.submission_state == "AVAILABLE"
            and (result.submission_response_state == "VALID" or retained_rejection is not None)
            and (result.submission_http_status in (409, 422) or retained_rejection is not None)
            and (not result.submission_delivery_uncertain or cancelled_rejection)
            and not result.has_pending_outcome
            and result.outcome is None
            and result.position_observation is None
            and result.submission_message_id == action.submit_message_id
            and result.submission_target == action.submit_target
            and (job.state != "CLOSED_BY_SCOPE" or result.has_submission_acceptance is False)
        ):
            return False
        predecessors = await self.capabilities.transport.list_unclosed_predecessors(
            session,
            caller=_caller(job),
            cycle_id=job.original_cycle_id,
            predecessor_ids=(action.transport_task_id,),
            rack_id=job.rack_id,
        )
        retained_predecessor = (
            retained_rejection is not None
            and not predecessors.complete
            and len(predecessors.unresolved) == 1
            and predecessors.unresolved[0].transport_task_id == action.transport_task_id
            and predecessors.unresolved[0].client_request_id == action.client_request_id
            and predecessors.unresolved[0].reason == "DELIVERY_OR_RESULT_UNCERTAIN"
        )
        if (
            (not predecessors.complete and not retained_predecessor)
            or (predecessors.unresolved and not retained_predecessor)
            or predecessors.caller != _caller(job)
            or predecessors.cycle_id != job.original_cycle_id
            or predecessors.rack_id != job.rack_id
            or predecessors.container_id is not None
            or predecessors.requested_ids != (action.transport_task_id,)
            or [(item.transport_task_id, item.client_request_id) for item in predecessors.items]
            != [(action.transport_task_id, action.client_request_id)]
        ):
            return False
        submission_rejection = (
            retained_rejection
            or result.closure_basis
            or dict(
                transport_task_id=result.transport_task_id,
                submission_message_id=result.submission_message_id,
                submission_target=result.submission_target,
                operation_id=result.operation_id,
                http_status=result.submission_http_status,
                response_code=result.submission_response_code,
                response_data=result.submission_response_data,
            )
        )
        return dict(
            action_id=action.id,
            submission_rejection=submission_rejection,
            responsibility_release={"kind": "SUBMIT_REJECTION", **submission_rejection},
            demand=asdict(demand),
            handoff=asdict(handoff),
        )

    async def retained_uncertain_rejection(self, session, action, result):
        if not (
            result.submission_delivery_uncertain is True
            and result.submission_message_id == action.submit_message_id
            and result.submission_target == action.submit_target
            and result.has_submission_acceptance is False
            and result.outcome is None
            and result.position_observation is None
            and not result.has_pending_outcome
        ):
            return None
        return await get_retained_submission_rejection(session, result)

    @staticmethod
    def _release_scope(job, basis, now_ms):
        job.pending = False
        job.completed_at_ms = now_ms
        job.closure_basis = {
            **job.closure_basis,
            "responsibility_release": _json({**basis, "completed_at_ms": now_ms}),
        }
        job.review_reason = None

    async def _release_unused_scope(self, session, job, actions, now_ms):
        if not self.has_external_responsibility(job, actions):
            self._release_scope(job, dict(kind="NO_PHYSICAL_INTENT"), now_ms)
            return True
        if (
            len(actions) != 1
            or actions[0].kind != "ENTER"
            or job.actual_position
            or job.position_action_id
        ):
            return False
        action = actions[0]
        if not await self._never_dispatched_move(session, job, action):
            return False
        self._release_scope(job, dict(kind="NEVER_DISPATCHED", action_id=action.id), now_ms)
        return True

    async def _never_dispatched_move(self, session, job, action):
        if (
            action.phase != "REGISTERED"
            or action.outcome
            or action.outcome_revision
            or action.position_observation
            or action.observation_revision
            or action.actual_position
            or action.position_revision
            or action.pending_revision
            or action.acceptance_basis
            or (action.basis or {}).get("unconsumed_locations")
        ):
            return None
        result = await self._result(session, job, action)
        if not (
            result
            and (
                self._matches_entry(job, action, result)
                if action.kind == "ENTER"
                else self._auto_move_matches(job, action)
                and result.frozen
                == {
                    "kind": "RACK_ROTATE" if action.kind == "ROTATE" else "RACK_MOVE",
                    "rack_id": job.rack_id,
                    "rcs_template_id": action.template,
                    "source": action.source,
                    "target": action.target,
                    **(
                        {"target_face": action.target_face}
                        if action.target_face is not None
                        else {}
                    ),
                }
            )
            and result.submission_state == "AVAILABLE"
            and result.submission_message_id == action.submit_message_id
            and result.submission_target == action.submit_target
            and result.submission_dispatch_started is False
            and result.submission_delivery_uncertain is False
            and result.submission_delivery_status in ("PENDING", "ABANDONED")
            and result.submission_response_state == "NONE"
            and not result.outcome
            and not result.position_observation
            and not result.member_facts
            and not result.has_pending_outcome
        ):
            return None
        acceptance = await self.capabilities.transport.get_submission_acceptance(
            session,
            transport_task_id=action.transport_task_id,
            client_request_id=action.client_request_id,
            caller=_caller(action),
        )
        return result if acceptance.state == "MISSING" else None

    async def _unclosed_ctu_box_moves(self, session, job):
        ids = tuple((job.closure_basis or {}).get("ctu_box_moves", ()))
        if not ids:
            return False
        predecessor = await self.capabilities.transport.list_unclosed_predecessors(
            session,
            caller=_caller(job),
            cycle_id=job.original_cycle_id,
            predecessor_ids=ids,
            rack_id=job.rack_id,
        )
        return not predecessor.complete or bool(predecessor.unresolved)

    async def _advance_stopped(self, session, job, actions, demand, handoff, now_ms):
        if await self._release_unused_scope(session, job, actions, now_ms):
            return
        rejection = await self._submission_rejection(session, job, actions, demand, handoff)
        if rejection:
            self._release_scope(job, dict(kind="SUBMIT_REJECTION", **rejection), now_ms)
            return
        last = actions[-1] if actions else None
        stopped_ctu = _ctu_task_stopped(job)
        task_cancelled = stopped_ctu and job.closure_basis["reason"] == "TASK_CANCELLED"
        unsent_action_id = None
        unsent_departure = None
        if last and last.kind == "DEPART" and last.transport_task_id:
            if await self._settle_departure(session, job, actions, now_ms) or not stopped_ctu:
                return
            unsent_departure = await self._never_dispatched_move(session, job, last)
            if unsent_departure is None:
                return
            unsent_action_id = last.id
        last_move = next((a for a in reversed(actions) if a.template in ("CTU01", "CTU02")), None)
        applied_actions = actions
        if (
            task_cancelled
            and last_move is not None
            and last_move.template == "CTU02"
            and last_move.previous_action_id == job.position_action_id
            and job.actual_position == _point(job.point)
            and await self._never_dispatched_move(session, job, last_move)
        ):
            unsent_action_id = unsent_action_id or last_move.id
            applied_actions = [a for a in actions if a is not last_move]
            last_move = next(a for a in applied_actions if a.id == job.position_action_id)
        cleanup = (
            stopped_ctu
            and last_move is not None
            and (
                job.closure_basis.get("ctu_return")
                or (last_move.outcome or {}).get("status") == "CANCELLED"
                or last.kind in ("DEPARTURE_DECIDE", "DEPART")
                or (
                    task_cancelled
                    and ("ctu_box_moves" in job.closure_basis or last_move.phase == "REGISTERED")
                )
            )
        )
        applied = await self._applied(session, job, applied_actions)
        if (
            cleanup
            and applied
            and job.position_action_id == last_move.id
            and job.actual_position == _point(job.point)
            and not await self._position_conflict(
                session, job.point, unsent_action_id=unsent_action_id
            )
            and not await self._unclosed_ctu_box_moves(session, job)
        ):
            job.closure_basis = {**job.closure_basis, "ctu_return": True}
            if last.kind in ("DEPARTURE_DECIDE", "DEPART"):
                message_id = (
                    last.message_id if last.kind == "DEPARTURE_DECIDE" else last.submit_message_id
                )
                operation_id = (
                    last.decision_operation_id
                    if last.kind == "DEPARTURE_DECIDE"
                    else last.submit_operation_id
                )
                if message_id is not None and operation_id is not None:
                    resumed = await self.capabilities.wms.outbox.resume_never_dispatched(
                        session,
                        scope=ScopeRef(job.scope_owner, job.scope_kind, job.scope_id),
                        message_id=message_id,
                        operation_id=operation_id,
                        reason=job.closure_basis["reason"],
                    )
                    if (
                        unsent_departure is not None
                        and unsent_departure.submission_delivery_status == "ABANDONED"
                        and not resumed
                    ):
                        job.review_reason = "CLEANUP_SUBMISSION_NEEDS_REVIEW"
                if last.kind == "DEPART":
                    return
            if last.kind != "DEPARTURE_DECIDE" or await self._consume_decision(
                session, job, last, now_ms
            ):
                await self._departure(session, job, actions, demand, handoff, now_ms)

    async def _applied(self, session, job, actions):
        """Refresh only original moves. Older unresolved observations still protect the line."""
        moves = [a for a in actions if a.kind in ("ENTER", "ROTATE") and a.phase != "WITHDRAWN"]
        if not moves:
            return False
        reason = None
        for action in moves:
            result = await self._result(session, job, action)
            if not result:
                action.phase = "REVIEW"
                reason = "ORIGINAL_RESULT_UNAVAILABLE"
                continue
            outcome, observation = result.outcome, result.position_observation
            if any(
                v["rack_id"] != job.rack_id
                or v["transport_task_id"] != action.transport_task_id
                or v["kind"] != result.kind
                for v in (outcome, observation)
                if v
            ):
                reason = "ORIGINAL_RESULT_MISMATCH"
                action.phase = "REVIEW"
                continue
            if outcome is not None and (
                action.outcome_revision is None
                or result.outcome_revision >= action.outcome_revision
            ):
                action.outcome, action.outcome_revision = outcome, result.outcome_revision
            if observation is not None and (
                action.observation_revision is None
                or observation["outcome_revision"] >= action.observation_revision
            ):
                action.position_observation, action.observation_revision = (
                    observation,
                    observation["outcome_revision"],
                )
            action.pending_revision = result.pending_revision
            newer_observation = (
                action.observation_revision is not None
                and action.observation_revision > (result.outcome_revision or 0)
            )
            actual = action.position_observation if newer_observation else outcome
            if actual:
                action.actual_position, action.actual_face = (
                    actual["final_position"],
                    actual["arrival_face"],
                )
                action.position_revision = actual["outcome_revision"]
            if actual and actual["final_position"] and (action is moves[-1] or newer_observation):
                job.actual_position, job.actual_face = (
                    actual["final_position"],
                    actual["arrival_face"],
                )
                job.position_action_id = action.id
            if newer_observation and (
                job.source_kind in XRAY_SOURCES or not _late_ctu_arrival(action)
            ):
                action.phase, reason = "REVIEW", "POSITION_CONFLICT"
            elif outcome is None:
                reason = reason or _submission_blocker(action, result) or "AWAITING_ORIGINAL_RESULT"
            elif (
                outcome["position_unknown"]
                or not outcome["final_position"]
                or result.has_pending_outcome
                or result.closure != "CLOSED"
                or result.outcome_revision != action.outcome_revision
            ):
                action.phase = "REVIEW"
                reason = reason or "UNRESOLVED_EXECUTION"
            elif outcome["status"] == "SUCCEEDED" and (
                outcome["final_position"] != action.target
                or (
                    action.target_face is not None and outcome["arrival_face"] != action.target_face
                )
            ):
                action.phase, reason = "REVIEW", "POSITION_CONFLICT"
            elif (
                job.source_kind in XRAY_SOURCES
                and outcome["status"] == "SUCCEEDED"
                and not result.arrival_face_reported
            ):
                action.phase, reason = "REVIEW", "ARRIVAL_FACE_UNPROVED"
            else:
                action.phase = "APPLIED"
        last = moves[-1]
        if (
            reason == "AWAITING_ORIGINAL_RESULT"
            and (last.kind, last.template, last.phase) == ("ROTATE", "CTU02", "REGISTERED")
            and last.pending_revision is None
            and last.previous_action_id is not None
            and job.position_action_id == last.previous_action_id
            and job.actual_position == last.source == last.target == _point(job.point)
        ):
            acceptance = self._validated_acceptance(
                job, last, await self._read_submission(session, last)
            )
            if acceptance is not None:
                last.acceptance_basis = asdict(acceptance)
                last.accepted_at_ms = acceptance.accepted_at
                # The previous face no longer occupies the point while the rotation is in flight.
                job.position_action_id = job.actual_position = job.actual_face = None
        if reason is None:
            ids = tuple(a.transport_task_id for a in moves)
            for start in range(0, len(ids), 100):
                result = await self.capabilities.transport.list_unclosed_predecessors(
                    session,
                    caller=_caller(job),
                    cycle_id=job.original_cycle_id,
                    predecessor_ids=ids[start : start + 100],
                    rack_id=job.rack_id,
                )
                chunk = moves[start : start + 100]
                if (
                    not result.complete
                    or result.unresolved
                    or result.caller != _caller(job)
                    or result.cycle_id != job.original_cycle_id
                    or result.rack_id != job.rack_id
                    or result.container_id is not None
                    or result.requested_ids != ids[start : start + 100]
                    or [
                        (item.transport_task_id, item.client_request_id, item.outcome_revision)
                        for item in result.items
                    ]
                    != [
                        (a.transport_task_id, a.client_request_id, a.outcome_revision)
                        for a in chunk
                    ]
                ):
                    reason = "UNRESOLVED_PREDECESSOR"
                    break
        # Consuming an applied non-success elsewhere does not release that point's protection.
        external = job.actual_position is not None and job.actual_position != _point(job.point)
        if reason is None and job.source_kind in ROLLER_SOURCES and not external:
            latest_cycle = await self._latest_ctu_arrival(session, job.work_line_id, job.point)
            if latest_cycle is not None and latest_cycle != job.original_cycle_id:
                reason = "POSITION_SUPERSEDED"
        job.review_reason = reason or ("POSITION_CONFLICT" if external else None)
        return reason is None

    async def _coarse_presence(self, session, job):
        proof = (job.resources or {}).get("wms_presence")
        if job.source_kind != "COARSE_WMS_PRESENT" or not isinstance(proof, dict):
            return False
        if (
            proof.get("operation") != "inbound.coarse_sorting.storage_allocate@v1"
            or proof.get("source_ref") != job.source_ref
            or proof.get("point") != job.point
        ):
            return False
        if await self.has_conflicting_responsibility(
            session, point=job.point, rack_id=job.rack_id, exclude_job_id=job.id
        ):
            return False
        result = await self.capabilities.wms.get_result(
            session,
            message_id=proof.get("message_id"),
            operation=proof["operation"],
            operation_id=proof.get("operation_id"),
        )
        data = result.response_data or {}
        return (
            result.availability == "FOUND"
            and result.response_state == "VALID"
            and (result.http_status, result.response_code) == (200, "DECIDED")
            and result.operation == proof["operation"]
            and result.operation_id == proof.get("operation_id")
            and result.message_id == proof.get("message_id")
            and data == proof.get("decision")
            and data.get("workline_code") == job.workline_code
            and data.get("result") in ("REPLACE_REQUIRED", "DEPART_REQUIRED")
            and data.get("current_rack") == {"rack_id": job.rack_id}
        )

    async def advance(
        self,
        session: AsyncSession,
        *,
        job_id: str,
        demand: PointDemand,
        handoff: DirectHandoff,
        now_ms: int,
        authorized_original_id: str | None = None,
        allow_new_departure: bool = True,
        withdraw_xray_departure: bool = False,
        allow_confirmed_cancelled_rejection: bool = False,
    ) -> RackProgress:
        job = await self._job(session, job_id, lock=True)
        if not job:
            raise LookupError("unknown owner job")
        actions = await self._actions(session, job, lock=True)
        if not job.pending:
            last = actions[-1] if actions else None
            xray = job.source_kind in XRAY_SOURCES
            recoverable = (
                (job.source_kind in ROLLER_SOURCES or xray)
                and (job.state == "NOT_ARRIVED" or _ctu_task_stopped(job))
                and last is not None
                and last.template in ("CTU01", "CTU02")
                and not _late_ctu_arrival(last)
            )
            if not recoverable:
                return _snapshot(job, actions)
            result = await self._result(session, job, last)
            if not result or not (result.position_observation or {}).get("arrival_receipt_id"):
                return _snapshot(job, actions)
            if xray and not _late_xray_arrival(job, last, result):
                return _snapshot(job, actions)
            # X-Ray restores occupancy in review without making the cancelled move usable.
            if not await self._applied(session, job, actions) and not xray:
                return _snapshot(job, actions)
            if job.state == "NOT_ARRIVED":
                last.basis = {**(last.basis or {}), "previous_not_arrived": job.closure_basis}
                job.state, job.closure_reason, job.closure_basis = "ACTIVE", None, None
            job.pending, job.completed_at_ms = True, None
            if xray:
                await session.flush()
                return _snapshot(job, actions)
        auto_scope_closure = job.source_kind in AUTO_SOURCES and (job.closure_basis or {}).get(
            "reason"
        ) in ("TASK_CANCELLED", "TASK_COMPLETED")
        if job.state == "CLOSED_BY_SCOPE" and auto_scope_closure:
            job.state = "ACTIVE"
            job.closure_reason = None
            job.closure_basis = None
        elif job.state == "CLOSED_BY_SCOPE":
            await self._advance_stopped(session, job, actions, demand, handoff, now_ms)
            await session.flush()
            return _snapshot(job, actions)
        rejection = await self._submission_rejection(
            session,
            job,
            actions,
            demand,
            handoff,
            allow_confirmed_cancelled_rejection=allow_confirmed_cancelled_rejection,
        )
        if rejection:
            _close(job, "NOT_ARRIVED", "NOT_ARRIVED", rejection, now_ms)
            return _snapshot(job, actions)
        original = actions[-1] if actions else None
        unbound = (
            original
            and original.kind in ("ENTER", "ROTATE", "DEPART")
            and original.phase == "REGISTERED"
            and original.transport_task_id is None
        )
        if unbound and (original.basis or {}).get("registration_at_cutover") != "LOCAL_ONLY":
            job.review_reason = "ORIGINAL_REGISTRATION_UNPROVED"
            return _snapshot(job, actions)
        if original and original.kind == "DEPART" and not unbound:
            if job.state == "RELEASING":
                await self._settle_departure(session, job, actions, now_ms)
                await session.flush()
            return _snapshot(job, actions)
        if job.source_kind == "COARSE_WMS_PRESENT":
            if not await self._coarse_presence(session, job):
                job.review_reason = "WMS_PRESENCE_UNPROVED"
                return _snapshot(job, actions)
            if job.review_reason == "WMS_PRESENCE_UNPROVED":
                job.review_reason = None
            if (
                actions
                and actions[-1].kind == "DEPARTURE_DECIDE"
                and not await self._consume_decision(session, job, actions[-1], now_ms)
            ):
                return _snapshot(job, actions)
            if (
                allow_new_departure
                and _at_point(demand, job)
                and demand.state == "NONE"
                and _at_point(handoff, job)
                and handoff.state == "CLEAR"
                and not await self.has_position_conflict(session, point=job.point)
            ):
                await self._departure(session, job, actions, demand, handoff, now_ms)
                await session.flush()
            return _snapshot(job, actions)
        predecessors = actions[:-1] if unbound else actions
        position = (
            next((a for a in predecessors if a.id == job.position_action_id), None)
            if unbound
            else None
        )
        original_position_revision = position.position_revision if position else None
        applied = await self._applied(session, job, predecessors)
        previous = predecessors[-1] if predecessors else None
        if previous and previous.kind == "DEPARTURE_DECIDE":
            if not await self._consume_decision(session, job, previous, now_ms):
                return _snapshot(job, actions)
            if (
                withdraw_xray_departure
                and applied
                and previous is original
                and self._withdraw_xray_wait(job, actions, demand, now_ms)
            ):
                await session.flush()
                return _snapshot(job, actions)
        known_demand = isinstance(demand, PointDemand) and _at_point(demand, job)
        clear = (
            isinstance(handoff, DirectHandoff)
            and _at_point(handoff, job)
            and handoff.state == "CLEAR"
        )
        current_position = next((a for a in predecessors if a.id == job.position_action_id), None)
        cleanup = (
            job.source_kind in ROLLER_SOURCES
            and applied
            and current_position is not None
            and current_position.template in ("CTU01", "CTU02")
            and (current_position.outcome or {}).get("status") == "CANCELLED"
            and job.actual_position == _point(job.point)
        )
        none = known_demand and (demand.state == "NONE" or (cleanup and clear))
        if none and job.state == "ACTIVE":
            job.release_requested = True
            job.release_basis = _json(asdict(demand))
        elif known_demand and demand.state == "CONTINUE" and job.state == "ACTIVE":
            job.release_requested = False
        authorized = (
            unbound
            and authorized_original_id == original.id
            and known_demand
            and clear
            and not await self.has_position_conflict(session, point=job.point)
        )
        if not actions or (unbound and original.kind == "ENTER" and not predecessors):
            if none and clear and not job.position_action_id and not job.actual_position:
                _close(
                    job,
                    "WITHDRAWN",
                    "WITHDRAWN",
                    dict(
                        demand=asdict(demand),
                        handoff=asdict(handoff),
                        **(
                            {
                                "action_id": original.id,
                                "client_request_id": original.client_request_id,
                                "registration_at_cutover": "LOCAL_ONLY",
                            }
                            if unbound
                            else {}
                        ),
                    ),
                    now_ms,
                )
            elif (
                authorized
                and demand.state == "CONTINUE"
                and job.state == "ACTIVE"
                and await self._entry_available(session, job)
            ):
                await self._bind_move(session, job, original)
            return _snapshot(job, actions)
        if unbound:
            if not (
                applied
                and position
                and position.id == job.position_action_id
                and position.position_revision == original_position_revision
                and position.outcome
                and job.actual_position == _point(job.point)
            ):
                return _snapshot(job, actions)
            if original.kind == "ROTATE" and job.state == "ACTIVE":
                if none and clear:
                    if await self.has_position_conflict(session, point=job.point):
                        job.review_reason = "OTHER_POSITION_CONFLICT"
                        return _snapshot(job, actions)
                    original.phase = "WITHDRAWN"
                    original.basis = {
                        **original.basis,
                        "withdrawn_at_ms": now_ms,
                        "withdrawal_reason": "NO_FACE_DEMAND",
                        "demand": _json(asdict(demand)),
                        "handoff": _json(asdict(handoff)),
                    }
                else:
                    if (
                        authorized
                        and demand.state == "CONTINUE"
                        and position.outcome["status"] == "SUCCEEDED"
                        and job.actual_face != original.target_face
                    ):
                        await self._bind_move(session, job, original)
                    return _snapshot(job, actions)
            elif not (
                authorized
                and original.kind == "DEPART"
                and job.state == "RELEASING"
                and (none or position.outcome["status"] == "SUCCEEDED")
                and previous
                and previous.kind == "DEPARTURE_DECIDE"
                and previous.phase == "READY"
                and previous.id == original.previous_action_id
            ):
                return _snapshot(job, actions)
        if not applied:
            return _snapshot(job, actions)
        actual = job.actual_position
        if actual != _point(job.point):
            location = actual["location_code"] if actual else None
            bindings = await session.scalars(select(WorkLine.position_bindings))
            frozen = await session.scalars(select(RackJob.resources).where(RackJob.pending))
            managed = location and (
                any(location in ((r or {}).get("positions") or {}).values() for r in frozen)
                or any(location in b.values() for b in bindings)
                or await session.scalar(
                    select(RackJob.id).where(RackJob.pending, RackJob.point == location).limit(1)
                )
                or await self._position_conflict(session, location, exclude_job_id=job.id)
            )
            move = actions[-1]
            if (
                location
                and not managed
                and (
                    move.kind == "ENTER"
                    or (move.template == "CTU02" and move.outcome["status"] == "CANCELLED")
                )
                and move.outcome["status"] in ("FAILED", "CANCELLED")
                # Coarse ENTER still owns the original failed move while awaiting resolution.
                and not (
                    job.source_kind in ("COARSE_INCOMING", *XRAY_SOURCES)
                    and move.outcome["status"] == "FAILED"
                )
                and known_demand
                and demand.state in ("CONTINUE", "NONE")
                and clear
            ):
                _close(
                    job,
                    "NOT_ARRIVED",
                    "NOT_ARRIVED",
                    dict(
                        action_id=move.id,
                        outcome=move.outcome,
                        demand=asdict(demand),
                        handoff=asdict(handoff),
                    ),
                    now_ms,
                )
            else:
                job.review_reason = "POSITION_CONFLICT"
        elif (
            allow_new_departure
            and clear
            and known_demand
            and demand.state in ("NONE", "CONTINUE")
            and (none or job.state == "RELEASING")
        ):
            if await self.has_position_conflict(
                session,
                point=job.point,
                ignore_task_id=job.task_id,
            ):
                job.review_reason = "OTHER_POSITION_CONFLICT"
            else:
                await self._departure(session, job, actions, demand, handoff, now_ms)
        await session.flush()
        return _snapshot(job, actions)

    @staticmethod
    def _withdraw_xray_wait(job, actions, demand, now_ms):
        last = actions[-1]
        if (
            job.source_kind not in XRAY_SOURCES
            or job.state != "RELEASING"
            or last.id != job.current_action_id
            or job.actual_position != _point(job.point)
            or not _at_point(demand, job)
            or demand.state != "CONTINUE"
            or len(demand.coverage) != 1
            or demand.coverage[0].anchor.kind != "put_target_decision"
        ):
            return False
        anchor = _json(asdict(demand.coverage[0].anchor))
        by_id = {a.id: a for a in actions}
        chain, action = [], last
        while action is not None and not _withdrawn_xray_wait(action):
            original = (action.basis or {}).get("demand", {}).get("coverage", [])
            if (
                action.kind != "DEPARTURE_DECIDE"
                or action.phase != "WAIT"
                or not any(item.get("anchor") == anchor for item in original)
            ):
                return False
            chain.append(action)
            action = by_id.get(action.previous_action_id)
        for action in chain:
            action.basis = {**action.basis, "xray_demand_withdrawn_at_ms": now_ms}
        job.state = "ACTIVE"
        job.release_requested = False
        job.current_action_id = job.position_action_id
        return True

    @staticmethod
    def _decision_request_error(job, previous):
        from app.businesses._components.rack_dispatch.request.rack_departure_decide_v1 import (
            OPERATION,
            DepartureRequest,
        )

        if (
            previous.operation != OPERATION
            or not previous.decision_operation_id
            or previous.message_id is None
            or previous.message_id <= 0
        ):
            return "INVALID_DEPARTURE_IDENTITY"
        try:
            original = DepartureRequest.model_validate(previous.request)
        except ValueError:
            return "INVALID_DEPARTURE_REQUEST"
        if (
            original.rack_id != job.rack_id
            or original.workline_code != job.workline_code
            or original.current_location.location_code != job.point
        ):
            return "INVALID_DEPARTURE_REQUEST"
        return None

    @staticmethod
    def _validate_decision(previous, stored):
        from app.businesses._components.rack_dispatch.request.rack_departure_decide_v1 import (
            DECISION,
        )

        try:
            decision = DECISION.validate_python(stored).model_dump(mode="json")
        except ValueError:
            return None, "INVALID_DEPARTURE_DECISION"
        if decision.get("rack_destination") == previous.request["current_location"]:
            return None, "INVALID_DEPARTURE_DESTINATION"
        return decision, None

    async def _consume_decision(self, session, job, previous, now_ms):
        """Read the original response once, including when new movement is blocked."""
        from app.businesses._components.rack_dispatch.request.rack_departure_decide_v1 import (
            OPERATION,
        )

        stored = previous.decision
        late_response_id = None
        if error := self._decision_request_error(job, previous):
            job.review_reason = error
            return False
        if stored is None:
            result = await self.capabilities.wms.get_result(
                session,
                message_id=previous.message_id,
                operation=previous.operation,
                operation_id=previous.decision_operation_id,
                stopped_reason=job.closure_basis["reason"] if _ctu_task_stopped(job) else None,
            )
            if (
                result.availability != "FOUND"
                or result.response_state != "VALID"
                or (result.message_id, result.operation, result.operation_id)
                != (previous.message_id, OPERATION, previous.decision_operation_id)
                or (result.http_status, result.response_code) != (200, "DECIDED")
            ):
                return False
            stored = result.response_data
            late_response_id = result.late_response_record_id
        decision, error = self._validate_decision(previous, stored)
        if error:
            job.review_reason = error
            return False
        if previous.decision is None:
            previous.phase = decision["result"]
            previous.decision = decision
            previous.decision_consumed_at_ms = now_ms
            if late_response_id is not None:
                previous.basis = {
                    **(previous.basis or {}),
                    "late_response_record_id": late_response_id,
                }
            if previous.phase == "WAIT":
                previous.due_at_ms = now_ms + decision["retry_after_ms"]
        return previous.phase == decision["result"]

    async def _departure(self, session, job, actions, demand, handoff, now_ms):
        from app.businesses._components.rack_dispatch.request.rack_departure_decide_v1 import (
            OPERATION,
            DepartureRequest,
        )

        last = actions[-1] if actions else None
        predecessor = actions[-2] if last and last.kind == "DEPART" else last
        previous = predecessor if predecessor and predecessor.kind == "DEPARTURE_DECIDE" else None
        if previous is None and job.source_kind in XRAY_SOURCES:
            # Even after a rotation, a new departure request must follow the original WAIT chain.
            previous = next((a for a in reversed(actions) if _withdrawn_xray_wait(a)), None)
        position = next((a for a in actions if a.id == job.position_action_id), None)
        # JSON-normalized original facts also allow a stable comparison after a database round trip.
        basis = _json(
            dict(
                demand=asdict(demand),
                handoff=asdict(handoff),
                position_action_id=position.id if position else None,
                outcome_revision=position.outcome_revision if position else None,
                wms_presence=job.resources.get("wms_presence")
                if job.source_kind == "COARSE_WMS_PRESENT"
                else None,
                position=job.actual_position,
                face=job.actual_face,
            )
        )
        statuses = {
            fact.version[0]
            for coverage in demand.coverage
            for fact in (coverage.anchor, *coverage.rows)
            if fact.kind == "task_status" and fact.key == (job.task_id,) and len(fact.version) == 1
        }
        basis["task_status"] = next(iter(statuses)) if len(statuses) == 1 else None
        if previous:
            if previous.phase == "READY":
                destination = previous.decision["rack_destination"]
                target = {
                    "kind": destination["type"],
                    "location_code": destination["location_code"],
                }
                if last.kind == "DEPART":
                    if last.target == target:
                        await self._bind_move(session, job, last)
                    else:
                        job.review_reason = "INVALID_DEPARTURE_INTENT"
                else:
                    await self._move(
                        session,
                        job,
                        actions,
                        "DEPART",
                        previous.decision_operation_id,
                        target,
                        None,
                    )
                return
            if now_ms < previous.due_at_ms:
                before = previous.basis or {}
                position_changed = all(
                    before.get(key) is not None
                    for key in ("position_action_id", "outcome_revision")
                ) and any(
                    basis[key] != before[key] for key in ("position_action_id", "outcome_revision")
                )
                status_changed = bool(
                    before.get("task_status")
                    and basis["task_status"]
                    and before["task_status"] != basis["task_status"]
                )
                if not job.source_kind.startswith("MANUAL_") or not (
                    position_changed or status_changed
                ):
                    return
        payload = DepartureRequest(
            workline_code=job.workline_code,
            rack_id=job.rack_id,
            current_location={"type": "RACK_POSITION", "location_code": job.point},
            current_face=None if job.source_kind in COARSE_SOURCES else job.actual_face,
        )
        op_id = retry_value(
            session, ("departure", job.id, last.ordinal if last else 0, job.actual_face), _id
        )
        message = await self.capabilities.wms.send(
            session,
            payload,
            operation_id=op_id,
            scope=ScopeRef(job.scope_owner, job.scope_kind, job.scope_id)
            if job.scope_owner and not _ctu_task_stopped(job)
            else None,
        )
        row = RackAction(
            id=retry_value(session, ("departure_action", op_id), _id),
            job_id=job.id,
            owner_domain=job.owner_domain,
            work_line_id=job.work_line_id,
            ordinal=last.ordinal + 1 if last else 1,
            kind="DEPARTURE_DECIDE",
            source_ref=previous.id if previous else position.id if position else job.source_ref,
            phase="REGISTERED",
            previous_action_id=previous.id if previous else None,
            previous_decision_phase="WAIT" if previous else None,
            caller=job.caller,
            source=_point(job.point),
            operation=OPERATION,
            decision_operation_id=op_id,
            message_id=message.message_id,
            request=payload.model_dump(mode="json"),
            basis=basis,
        )
        job.current_action_id = row.id
        session.add(row)
        actions.append(row)
        if not _ctu_task_stopped(job):
            job.state = "RELEASING"
        if not previous:
            job.release_basis = basis

    def _departure_intent_error(self, job, actions):
        action = actions[-1]
        ready = next((a for a in actions if a.id == action.previous_action_id), None)
        if (
            action.id != job.current_action_id
            or action.kind != "DEPART"
            or action.completion_rule != "ACCEPTED_DEPARTURE"
            or not ready
            or ready.kind != "DEPARTURE_DECIDE"
            or ready.phase != "READY"
            or not ready.decision
            or (
                job.source_kind in AUTO_SOURCES and action.source_ref != ready.decision_operation_id
            )
            or action.template != _templates(job)["DEPART"]
            or action.source != _point(job.point)
            or action.target_face is not None
            or action.caller != job.caller
        ):
            return "INVALID_DEPARTURE_INTENT"
        if error := self._decision_request_error(job, ready):
            return error
        decision, error = self._validate_decision(ready, ready.decision)
        if error:
            return error
        if decision["result"] != "READY":
            return "INVALID_DEPARTURE_INTENT"
        destination = decision["rack_destination"]
        if action.target != {
            "kind": destination["type"],
            "location_code": destination["location_code"],
        }:
            return "INVALID_DEPARTURE_INTENT"
        return None

    async def _expired_auto_departure(self, session, job, action, submission):
        if not (
            job.owner_domain == "smt_auto"
            and job.source_kind in AUTO_SOURCES
            and job.state == "RELEASING"
            and job.pending
            and job.release_requested
            and job.review_reason in (None, DEPART_SUBMISSION_EXPIRED)
            and action.template == "F01"
            and action.phase == "REGISTERED"
            and action.acceptance_basis is None
            and action.accepted_at_ms is None
            and submission.state == "MISSING"
            and submission.basis is None
        ):
            return False
        result = await self._result(session, job, action)
        return bool(
            result
            and result.submission_state == "AVAILABLE"
            and result.submission_message_id == action.submit_message_id
            and result.submission_target == action.submit_target
            and result.has_submission_acceptance is False
            and result.submission_delivery_status == "EXPIRED"
        )

    async def _settle_departure(self, session, job, actions, now_ms) -> bool:
        if error := self._departure_intent_error(job, actions):
            job.review_reason = error
            return False
        action = actions[-1]
        submission = await self._read_submission(session, action)
        acceptance = self._validated_acceptance(job, action, submission)
        if acceptance is not None:
            action.phase = "ACCEPTED"
            action.acceptance_basis = asdict(acceptance)
            action.accepted_at_ms = acceptance.accepted_at
            reason = "DEPARTURE_ACK"
            proof = dict(action_id=action.id, acceptance_basis=action.acceptance_basis)
        else:
            if action.template != "CTU03":
                if await self._expired_auto_departure(session, job, action, submission):
                    job.review_reason = DEPART_SUBMISSION_EXPIRED
                elif job.review_reason == DEPART_SUBMISSION_EXPIRED:
                    job.review_reason = None
                return False
            result = await self._result(session, job, action)
            proof = self._storage_rejection_proof(job, action, result)
            if proof is None:
                job.review_reason = _submission_blocker(action, result)
                return False
            reason = "RACK_ALREADY_IN_STORAGE"
            job.actual_position = job.actual_face = None
        if job.state == "CLOSED_BY_SCOPE":
            self._release_scope(job, dict(kind=reason, **proof), now_ms)
        else:
            _close(job, "COMPLETED", reason, proof, now_ms)
        return True

    @staticmethod
    def _storage_rejection_proof(job, action, result, *, retained=None):
        if not (
            result
            and action.phase == "REGISTERED"
            and action.template == "CTU03"
            and result.frozen
            == {
                "kind": "RACK_MOVE",
                "rack_id": job.rack_id,
                "rcs_template_id": "CTU03",
                "source": action.source,
                "target": action.target,
            }
        ):
            return None
        if result.submission_state == "UNAVAILABLE" and isinstance(retained, dict):
            # Cleanup removes the delivery row. The live task still checks for newer evidence.
            status = retained.get("http_status")
            code = retained.get("response_code")
            data = retained.get("response_data")
            if not (
                type(retained.get("submission_message_id")) is int
                and action.submit_message_id is not None
                and action.submit_message_id > 0
                and action.submit_target
                and result.matches_rack_storage_rejection(status, code, data)
            ):
                return None
        else:
            if not (
                result.rack_already_in_storage
                and result.submission_message_id == action.submit_message_id
                and result.submission_target == action.submit_target
            ):
                return None
            status = result.submission_http_status
            code = result.submission_response_code
            data = result.submission_response_data
        return dict(
            action_id=action.id,
            transport_task_id=result.transport_task_id,
            operation_id=result.operation_id,
            submission_message_id=action.submit_message_id,
            http_status=status,
            response_code=code,
            response_data=data,
        )

    async def _read_submission(self, session, action):
        return await self.capabilities.transport.get_submission_acceptance(
            session,
            transport_task_id=action.transport_task_id,
            client_request_id=action.client_request_id,
            caller=_caller(action),
        )

    def _validated_acceptance(self, job, action, acceptance):
        basis = acceptance.basis
        if (
            acceptance.state != "ACCEPTED"
            or basis is None
            or not self._matches_acceptance(job, action, basis)
        ):
            return None
        return basis

    @staticmethod
    def _matches_acceptance(job, action, basis):
        kind = "RACK_ROTATE" if action.kind == "ROTATE" else "RACK_MOVE"
        return not (
            basis.owner_domain != job.owner_domain
            or basis.cycle_id != job.original_cycle_id
            or basis.caller != _caller(action)
            or (basis.kind, basis.operation) != (kind, TRANSPORT_OPERATION)
            or basis.transport_task_id != action.transport_task_id
            or basis.business_key != action.transport_task_id
            or basis.client_request_id != action.client_request_id
            or basis.operation_id != action.submit_operation_id
            or basis.message_id != action.submit_message_id
            or basis.target != action.submit_target
            or (basis.http_status, basis.response_code)
            not in ((202, "RECEIVED"), (200, "DUPLICATE"))
            or basis.frozen
            != {
                "kind": kind,
                "rack_id": job.rack_id,
                "rcs_template_id": action.template,
                "source": action.source,
                "target": action.target,
                **({"target_face": action.target_face} if action.kind == "ROTATE" else {}),
            }
        )


def _auto_rack():
    return (RackJob.owner_domain == "smt_auto") & RackJob.source_kind.in_(AUTO_SOURCES)


def pending_auto_message_ids():
    """Keep the HTTP attempts alongside their original pending AUTO messages."""
    message = func.coalesce(RackAction.message_id, RackAction.submit_message_id)
    return (
        select(message)
        .join(RackJob, RackAction.job_id == RackJob.id)
        .where(RackJob.pending, _auto_rack(), message.is_not(None))
    )


async def pending_message_references(session, *, candidate_ids):
    """Original active rack references for one cleanup batch, including their line owners."""
    if not candidate_ids:
        return ()
    rows = await session.execute(
        select(RackJob.work_line_id, RackAction.message_id, RackAction.submit_message_id)
        .join(RackAction, RackAction.job_id == RackJob.id)
        .where(
            RackJob.pending.is_(True),
            RackJob.source_kind.in_(("ROLLER_ORDINARY", "ROLLER_DRAIN", *XRAY_SOURCES))
            | _auto_rack()
            | (
                (RackJob.owner_domain == "coarse_sorting") & RackJob.source_kind.in_(COARSE_SOURCES)
            ),
            (RackAction.message_id.in_(candidate_ids))
            | (RackAction.submit_message_id.in_(candidate_ids)),
        )
    )
    return tuple(
        (line, identity)
        for line, message, submission in rows
        for identity in (message, submission)
        if identity in candidate_ids
    )


async def get_job(session, *, owner_domain, job_id):
    """Pure original job projection for reference retention."""
    job = await session.scalar(
        select(RackJob).where(RackJob.owner_domain == owner_domain, RackJob.id == job_id)
    )
    if job is None:
        return None
    actions = list(
        await session.scalars(
            select(RackAction).where(RackAction.job_id == job.id).order_by(RackAction.ordinal)
        )
    )
    return _snapshot(job, actions)
