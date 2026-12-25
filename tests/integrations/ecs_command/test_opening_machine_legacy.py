import pytest

from app.businesses.opening_machine.ecs_command import CartonLoadRequest, OpenCarton
from app.integrations.ecs_command import PROTOCOL_RETRY_WINDOW, UnsupportedEcsCommand
from app.integrations.ecs_command.routing import RouteSnapshot


@pytest.mark.asyncio
async def test_legacy_ecs_route_rejects_load_request_before_retrying_open_carton(ecs):
    from app.integrations.ecs_command import compile_commands

    _, annexes = compile_commands(OpenCarton)
    ecs.service.annexes.update(annexes)

    class LegacyRoutes:
        async def resolve_declared(self, session, device_code, declaration):
            return RouteSnapshot(
                device_code,
                "http://legacy-ecs.test",
                "legacy-route",
                "v1",
                "opening_machine.open_carton",
                "1",
                ("OPEN_CARTON",),
                PROTOCOL_RETRY_WINDOW,
            )

    ecs.service.routes = LegacyRoutes()
    request = CartonLoadRequest(
        task_id="OPEN-LEGACY-ECS",
        carton_id="CARTON-001",
        product_code="548",
        cover_type="UPPER",
        planned_qty=5,
        max_get_layers=3,
        source_command_code="pick-001",
    )
    async with ecs.factory.begin() as session:
        with pytest.raises(UnsupportedEcsCommand):
            await ecs.service.create(
                session,
                owner=ecs.owner,
                call_key="k2",
                device_code="D1",
                timeout_ms=30000,
                command=request,
            )
        created = await ecs.service.create(
            session,
            owner=ecs.owner,
            call_key="k2",
            device_code="D1",
            timeout_ms=30000,
            command=request.as_open_carton(),
        )
    assert created.command_code
