import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.models import AuditLog, WorkLine
from app.schemas.workline import WorkLineCreate, WorkLineUpdate
from app.services import workline_service as service
from app.services.asset_audit import AssetActor
from tests.helpers import add_bound_device, workline_definition_lookup

ACTOR = AssetActor(1, "business-test", None, None)


async def test_xray_workline_code_must_fit_the_wms_contract(db):
    from app.businesses import catalog

    with pytest.raises(AppError, match="工作线编码"):
        await service.create_workline(
            db,
            WorkLineCreate(line_code="X 射线 01", line_name="Line", business_code="xray"),
            actor=ACTOR,
            definition_lookup=catalog.effective_definition,
        )


async def test_existing_xray_line_with_invalid_code_reports_configuration_error(db):
    from app.businesses import catalog
    from app.services.device_bindings import resolve_binding

    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1", role="XRAY")
    line.business_code = "xray"
    line.line_code = "X 射线 01"
    await db.commit()
    binding = await resolve_binding(db, "D1")
    assert (
        await service.business_configuration_issue(
            db,
            binding,
            "xray",
            definition_lookup=catalog.effective_definition,
            required_device_roles=("XRAY",),
        )
        == "WORKLINE_CODE_INVALID"
    )


@pytest.mark.parametrize("line_code", ["XRAY-01", "X 射线 01"])
async def test_selecting_xray_validates_existing_code_before_changing_configuration(db, line_code):
    from app.businesses import catalog

    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1", line_code=line_code)
    line.device_bindings = {}
    line.position_bindings = {}
    await db.commit()
    line_id = line.id
    data = WorkLineUpdate(line_name="X-Ray", version=1, business_code="xray")
    if line_code == "XRAY-01":
        changed = await service.update_workline(
            db, line_id, data, actor=ACTOR, definition_lookup=catalog.effective_definition
        )
        assert changed.business_code == "xray" and changed.version == 2
    else:
        with pytest.raises(AppError, match="工作线编码"):
            await service.update_workline(
                db, line_id, data, actor=ACTOR, definition_lookup=catalog.effective_definition
            )
        unchanged = await service.read_workline(db, line_id)
        assert unchanged.business_code is None and unchanged.version == 1
        assert unchanged.line_name == "Test line"
        assert await db.scalar(select(AuditLog.id)) is None


async def test_workline_enable_state_defaults_and_updates_are_audited(db):
    created = await service.create_workline(
        db,
        WorkLineCreate(line_code="ENABLED", line_name="Line", business_code="test_sorting"),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert created.is_enabled is True
    changed = await service.update_workline(
        db,
        created.id,
        WorkLineUpdate(line_name="Line", version=1, is_enabled=False),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert changed.is_enabled is False
    unchanged = await service.update_workline(
        db,
        created.id,
        WorkLineUpdate(line_name="Renamed", version=2),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert unchanged.is_enabled is False
    audits = list(await db.scalars(select(AuditLog).order_by(AuditLog.id)))
    assert audits[0].detail["after"]["is_enabled"] is True
    assert audits[1].detail["before"]["is_enabled"] is True
    assert audits[1].detail["after"]["is_enabled"] is False
    assert audits[2].detail["before"]["is_enabled"] is False
    assert audits[2].detail["after"]["is_enabled"] is False


async def test_workline_can_be_created_disabled(db):
    created = await service.create_workline(
        db,
        WorkLineCreate(
            line_code="DISABLED", line_name="Line", business_code="test_sorting", is_enabled=False
        ),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert (await service.read_workline(db, created.id)).is_enabled is False


async def test_workline_position_capacity_survives_omitted_update(db):
    from app.businesses.definitions import BusinessDefinition, PositionSlot

    definition = BusinessDefinition(
        code="test_sorting",
        display_name="Test",
        position_slots=(
            PositionSlot(slot_key="FIVE_RACK", display_name="Rack", position_type="RACK_POSITION"),
        ),
    )
    created = await service.create_workline(
        db,
        WorkLineCreate(
            line_code="LIMIT",
            line_name="Line",
            business_code="test_sorting",
            position_bindings={"FIVE_RACK": "P"},
            positions=[{"position_code": "P", "capacity": 3}],
        ),
        actor=ACTOR,
        definition_lookup=lambda code: definition,
    )
    assert (await service.read_workline(db, created.id)).positions[0].capacity == 3
    changed = await service.update_workline(
        db,
        created.id,
        WorkLineUpdate(line_name="Renamed", version=1),
        actor=ACTOR,
        definition_lookup=lambda code: definition,
    )
    assert changed.positions[0].capacity == 3 and changed.version == 2


@pytest.mark.parametrize("value", [0, 1, "true", "false", None])
@pytest.mark.parametrize("model", [WorkLineCreate, WorkLineUpdate])
def test_workline_enable_state_requires_a_boolean(model, value):
    data = dict(line_name="Line", is_enabled=value)
    data.update(
        dict(line_code="LINE", business_code="test_sorting")
        if model is WorkLineCreate
        else dict(version=1)
    )
    with pytest.raises(ValueError):
        model(**data)


async def test_unknown_business_uses_invalid_request_and_rolls_back(db):
    with pytest.raises(AppError) as error:
        await service.create_workline(
            db,
            WorkLineCreate(line_code="L1", line_name="Line", business_code="missing"),
            actor=ACTOR,
            definition_lookup=workline_definition_lookup,
        )
    assert error.value.code == "INVALID_REQUEST"
    assert await db.scalar(select(WorkLine.id)) is None
    assert await db.scalar(select(AuditLog.id)) is None


async def test_partial_bindings_can_save_but_wrong_keys_cannot(db):
    line, device, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1")
    line.device_bindings = {}
    line.position_bindings = {}
    await db.commit()
    line_id = line.id
    selected = await service.update_workline(
        db,
        line_id,
        WorkLineUpdate(line_name="Line", version=1, business_code="test_sorting"),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert selected.device_bindings == selected.position_bindings == {}
    for updates in [
        {"device_bindings": {"UNKNOWN": "D1"}},
        {"position_bindings": {"UNKNOWN": "P1"}},
    ]:
        with pytest.raises(AppError) as error:
            await service.update_workline(
                db,
                line_id,
                WorkLineUpdate(line_name="Line", version=2, **updates),
                actor=ACTOR,
                definition_lookup=workline_definition_lookup,
            )
        assert error.value.code == "INVALID_REQUEST"
        assert (await service.read_workline(db, line_id)).version == 2
    saved = await service.update_workline(
        db,
        line_id,
        WorkLineUpdate(
            line_name="Line",
            version=2,
            device_bindings={"SCAN1": "D1"},
            position_bindings={"INLET": "just-a-string"},
        ),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert saved.version == 3


async def test_selecting_business_rechecks_existing_bindings_atomically(db):
    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1", role="OLD_ROLE")
    await db.commit()
    line_id = line.id
    with pytest.raises(AppError) as error:
        await service.update_workline(
            db,
            line_id,
            WorkLineUpdate(line_name="Changed", version=1, business_code="test_sorting"),
            actor=ACTOR,
            definition_lookup=workline_definition_lookup,
        )
    assert error.value.code == "INVALID_REQUEST"
    current = await service.read_workline(db, line_id)
    assert current.business_code is None and current.version == 1
    assert current.line_name == "Test line"
    assert await db.scalar(select(AuditLog.id)) is None
    changed = await service.update_workline(
        db,
        line_id,
        WorkLineUpdate(
            line_name="Changed",
            version=1,
            business_code="test_sorting",
            device_bindings={"SCAN1": "D1"},
        ),
        actor=ACTOR,
        definition_lookup=workline_definition_lookup,
    )
    assert changed.business_code == "test_sorting" and changed.version == 2


async def test_cross_line_or_duplicate_device_is_rejected(db):
    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1")
    other, _, _ = await add_bound_device(db, "D2", "http://127.0.0.1:1")
    await db.commit()
    with pytest.raises(AppError) as error:
        await service.update_workline(
            db,
            line.id,
            WorkLineUpdate(
                line_name="Line",
                version=1,
                business_code="test_sorting",
                device_bindings={"SCAN1": "D2"},
            ),
            actor=ACTOR,
            definition_lookup=workline_definition_lookup,
        )
    assert error.value.code == "CONFLICT"
    with pytest.raises(ValueError):
        WorkLineUpdate(line_name="Line", version=1, device_bindings={"SCAN1": "D1", "SCAN2": "D1"})


async def test_configuration_issue_checks_locked_line_and_current_definition(db):
    from app.services.device_bindings import resolve_binding

    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1")
    await db.commit()

    async def issue(code="test_sorting", lookup=workline_definition_lookup):
        await db.flush()
        binding = await resolve_binding(db, "D1")
        assert binding is not None
        return await service.business_configuration_issue(
            db, binding, code, definition_lookup=lookup
        )

    assert await issue() == "WORKLINE_BUSINESS_MISMATCH"
    line.business_code = "other_sorting"
    assert await issue() == "WORKLINE_BUSINESS_MISMATCH"
    line.business_code = "test_sorting"
    assert await issue() is None
    line.position_bindings = {}
    assert await issue() == "WORKLINE_CONFIGURATION_INCOMPLETE"
    line.position_bindings = {"INLET": "unverified-position"}
    line.device_bindings = {"SCAN2": "D1"}
    assert await issue() == "WORKLINE_CONFIGURATION_INCOMPLETE"
    line.device_bindings = {"UNKNOWN": "D1"}
    assert await issue() == "WORKLINE_CONFIGURATION_INCOMPLETE"
    line.device_bindings = {"SCAN1": "D1"}
    assert await issue("missing") == "WORKLINE_BUSINESS_MISMATCH"

    def unavailable(code):
        raise LookupError(code)

    assert await issue(lookup=unavailable) == "WORKLINE_CONFIGURATION_INCOMPLETE"

    def broken(code):
        raise RuntimeError("catalog failed")

    with pytest.raises(RuntimeError, match="catalog failed"):
        await issue(lookup=broken)


@pytest.mark.parametrize("change", ["version", "bindings", "delete"])
async def test_configuration_issue_does_not_hide_binding_races(db, change):
    from app.services.device_bindings import resolve_binding

    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1")
    line.business_code = "test_sorting"
    await db.commit()
    binding = await resolve_binding(db, "D1")
    if change == "version":
        line.version += 1
    elif change == "bindings":
        line.position_bindings = {"INLET": "changed"}
    else:
        await db.delete(line)
    await db.flush()
    with pytest.raises(AppError) as error:
        await service.business_configuration_issue(
            db, binding, "test_sorting", definition_lookup=workline_definition_lookup
        )
    assert error.value.code == "CONFLICT"


async def test_configuration_issue_propagates_database_failure(db, monkeypatch):
    from app.services.device_bindings import resolve_binding

    line, _, _ = await add_bound_device(db, "D1", "http://127.0.0.1:1")
    line.business_code = "test_sorting"
    await db.commit()
    binding = await resolve_binding(db, "D1")

    async def unavailable(*args, **kwargs):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(db, "get", unavailable)
    with pytest.raises(RuntimeError, match="database unavailable"):
        await service.business_configuration_issue(
            db, binding, "test_sorting", definition_lookup=workline_definition_lookup
        )


async def test_operation_resource_subset_preserves_business_and_binding_guards(db):
    from app.businesses.definitions import BusinessDefinition, DeviceRole, PositionSlot
    from app.services.device_bindings import resolve_binding

    line, _, _ = await add_bound_device(db, "D3", "http://127.0.0.1:1", role="SCAN3")
    line.business_code = "manual_test"
    line.position_bindings = {}
    await db.commit()
    definition = BusinessDefinition(
        code="manual_test",
        display_name="Manual",
        device_roles=(
            DeviceRole(role_key="SCAN1", display_name="Input"),
            DeviceRole(role_key="SCAN3", display_name="Return"),
        ),
        position_slots=(
            PositionSlot(
                position_type="HANDOFF_POSITION", slot_key="OUTLET", display_name="Outlet"
            ),
        ),
    )
    binding = await resolve_binding(db, "D3")

    async def issue(**kwargs):
        return await service.business_configuration_issue(
            db, binding, "manual_test", definition_lookup=lambda _: definition, **kwargs
        )

    assert await issue() == "WORKLINE_CONFIGURATION_INCOMPLETE"
    assert await issue(required_device_roles=("SCAN3",), required_position_slots=()) is None
    with pytest.raises(ValueError, match="declared"):
        await issue(required_device_roles=("UNDECLARED",), required_position_slots=())
    line.business_code = "other"
    await db.flush()
    assert await issue(required_device_roles=("SCAN3",), required_position_slots=()) == (
        "WORKLINE_BUSINESS_MISMATCH"
    )


@pytest.mark.parametrize("case", ["allowed", "undeclared", "other_line", "missing_device"])
async def test_new_command_requires_declared_contract_and_own_workline(db, monkeypatch, case):
    from dataclasses import replace

    from pydantic import BaseModel, ConfigDict

    from app.businesses import catalog
    from app.businesses.definitions import DeviceRole
    from app.integrations.ecs_callback import registry as events
    from app.integrations.ecs_command import CommandOwner, ecs_command
    from app.integrations.ecs_command.contracts import ErrorDetail
    from app.integrations.wms_callback import registry as callbacks
    from app.integrations.wms_request import operation as requests
    from app.services.device_routes import authorize_new_command
    from tests.helpers import business_composition

    class Result(BaseModel):
        model_config = ConfigDict(strict=True, extra="ignore")
        qty: int

    @ecs_command(
        "MOVE",
        device_roles=("SCAN1",),
        annex_id="auth",
        annex_version="1",
        result=Result,
        error=ErrorDetail,
        timeout_min_ms=1,
        timeout_max_ms=60000,
    )
    class Move(BaseModel):
        model_config = ConfigDict(strict=True, extra="ignore")
        qty: int

    first, second = business_composition("first"), business_composition("second")
    for entry in (first, second):
        entry.DEFINITION = replace(
            entry.DEFINITION,
            initial_entries=(),
            device_roles=(DeviceRole(role_key="SCAN1", display_name="Scan"),),
        )
        entry.ENTRY_MODULES = ()
    first.COMMANDS = (Move,)
    monkeypatch.setattr(catalog, "entries", lambda: (first, second))
    monkeypatch.setattr(catalog, "_validated_entries", None)
    monkeypatch.setattr(events, "_registry", {})
    monkeypatch.setattr(callbacks, "_registry", {})
    monkeypatch.setattr(requests, "_registry", {})
    catalog.validate_business_contracts()
    line, device, _ = await add_bound_device(db, "AUTH-1", "http://127.0.0.1:1")
    line.business_code = "first" if case in {"allowed", "missing_device"} else "second"
    await db.flush()
    owner = CommandOwner(domain="second" if case == "undeclared" else "first")
    device_code = "unknown" if case == "missing_device" else device.device_code
    if case == "allowed":
        await authorize_new_command(db, owner, device_code, Move)
    else:
        with pytest.raises(ValueError, match="configured|authorized"):
            await authorize_new_command(db, owner, device_code, Move)


async def test_exception_notify_authorization_checks_workline_without_role(monkeypatch):
    from dataclasses import replace
    from types import SimpleNamespace

    from app.businesses import catalog
    from app.businesses._shared.exception_notify import ExceptionNotify
    from app.integrations.ecs_callback import registry as events
    from app.integrations.ecs_command import CommandOwner
    from app.integrations.wms_callback import registry as callbacks
    from app.integrations.wms_request import operation as requests
    from app.services import device_routes
    from tests.helpers import business_composition

    class Bound:
        device_code = "D9"
        work_line_id = 7

        @property
        def device_role(self):
            raise AssertionError("device_role was read")

    class Session:
        def __init__(self, business_code):
            self.business_code = business_code

        async def get(self, model, ident, populate_existing=False):
            assert ident == 7
            return SimpleNamespace(business_code=self.business_code)

    entry = business_composition("first")
    entry.DEFINITION = replace(entry.DEFINITION, initial_entries=())
    entry.ENTRY_MODULES = ()
    monkeypatch.setattr(catalog, "entries", lambda: (entry,))
    monkeypatch.setattr(catalog, "_validated_entries", None)
    monkeypatch.setattr(events, "_registry", {})
    monkeypatch.setattr(callbacks, "_registry", {})
    monkeypatch.setattr(requests, "_registry", {})
    catalog.validate_business_contracts()

    async def resolve_binding(session, device_code):
        assert device_code == "D9"
        return Bound()

    monkeypatch.setattr(device_routes, "resolve_binding", resolve_binding)
    await device_routes.authorize_new_command(
        Session("first"), CommandOwner(domain="first"), "D9", ExceptionNotify
    )
    with pytest.raises(ValueError, match="authorized"):
        await device_routes.authorize_new_command(
            Session("second"), CommandOwner(domain="first"), "D9", ExceptionNotify
        )
