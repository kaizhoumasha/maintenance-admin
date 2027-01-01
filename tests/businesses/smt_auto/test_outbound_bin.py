# ruff: noqa: F405
from tests.businesses.smt_auto._outbound_support import *  # noqa: F401,F403


async def _start_outbound_bin(host, **extra):
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
    await host.settle(
        "outbound.bin.work_plan@v1",
        dict(
            result="READY",
            cell_id="C1",
            cell_index=1,
            bin_type=8,
            reel_layer=2,
            reel_thickness=15.3,
            size_inch=7,
            reel_diameter=179,
            **extra,
        ),
    )
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        plate = await session.scalar(select(AutoOutboundPlate))
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=40)
        return work.arrival_id, plate.id, plate.pick_command_code


def _enable_exception_notify(host):
    from app.businesses._shared.exception_notify import ExceptionNotify

    _, annexes = compile_commands(ExceptionNotify)
    host.ecs.annexes.update(annexes)


async def test_bin_pick_empty_notifies_wms_releases_and_routes_scan3_ng(outbound_host):
    host = outbound_host
    _enable_exception_notify(host)
    arrival_id, plate_id, pick_code = await _start_outbound_bin(host)

    assert (await host.arm_result(pick_code, status="FAILED", empty=True)).status_code == 200
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
        work = await session.get(AutoBinWork, host.work_id)
        round_ = await session.scalar(
            select(AutoOutboundDecisionRound).where(
                AutoOutboundDecisionRound.plate_id == plate_id,
                AutoOutboundDecisionRound.purpose == "EMPTY_DECIDE",
            )
        )
        assert round_ is not None
        assert round_.operation == "outbound.source.empty_decide@v1"
        assert round_.unresolved
        assert plate.pending is True
        assert plate.source_closed_basis is None
        assert plate.physical_closure_basis == {
            "kind": "PICK_EMPTY_NG",
            "command_code": pick_code,
        }
        assert not await session.scalar(
            select(EcsCommand.command_code).where(
                EcsCommand.task_type == "EXCEPTION_NOTIFY",
                EcsCommand.call_key.like(f"%{pick_code}"),
            )
        )
        assert work.terminal_basis == {
            "kind": "PICK_EMPTY_NG",
            "bin_route": "NG",
            "plate_id": plate_id,
            "round_id": round_.id,
        }
        from app.businesses.smt_auto.task_flow import TaskFlow

        flow = TaskFlow(
            host.requests,
            roller=host.roller,
            dispatch=host.dispatch,
            outbound=host.outbound,
        )
        assert (
            await flow.release_bin(session, work_line_id=1, arrival_id=arrival_id, now_ms=51)
            == "WAITING"
        )
        assert (await session.get(AutoBinWork, host.work_id)).release_command_code is None

    await host.settle("outbound.source.empty_decide@v1", {"result": "SOURCE_DONE"})
    async with host.factory.begin() as session:
        from app.businesses.smt_auto.service import SmtAutoService

        service = object.__new__(SmtAutoService)
        service.wms = host.requests
        service.dispatch = host.dispatch
        service.roller = host.roller
        service.inbound = SimpleNamespace(settings={})
        service.outbound = host.outbound
        assert (
            await service.advance_original(
                session,
                "OUTBOUND_DECISION",
                round_.operation_id,
                operation=round_.operation,
                now_ms=55,
            )
            is not None
        )
        plate = await session.get(AutoOutboundPlate, plate_id)
        round_ = await session.get(AutoOutboundDecisionRound, round_.id)
        assert not round_.unresolved
        assert round_.consumed_at_ms == 55
        assert round_.response_snapshot["data"] == {"result": "SOURCE_DONE"}
        assert plate.final_decision_round_id == round_.id
        assert plate.source_closed_basis == {"kind": "SOURCE_DONE", "round_id": round_.id}
        assert plate.pending is False

        assert (
            await flow.release_bin(session, work_line_id=1, arrival_id=arrival_id, now_ms=60)
            == "RELEASING"
        )
        release_code = (await session.get(AutoBinWork, host.work_id)).release_command_code
        assert release_code

    await host.result(release_code)
    async with host.factory.begin() as session:
        assert (
            await flow.release_bin(session, work_line_id=1, arrival_id=arrival_id, now_ms=70)
            == "RELEASED"
        )

    await host.scan(point="SCAN3", timestamp=80, bin_code="A000000001-C")
    async with host.factory.begin() as session:
        table = host.roller.tables["bin_return"]
        row = (
            (
                await session.execute(
                    select(table).where(
                        table.c.work_line_id == 1,
                        table.c.bin_code == "A000000001",
                    )
                )
            )
            .mappings()
            .one()
        )
        assert row["scan3_command_code"]
        command = await session.scalar(
            select(EcsCommand).where(EcsCommand.command_code == row["scan3_command_code"])
        )
        assert command.task_type == "MOVE_LEFT"
        scan3_code = command.command_code

    await host.result(scan3_code)
    async with host.factory.begin() as session:
        assert await flow.advance(session, task_id="t", now_ms=100) == "CONFIRMING"
        completion = await session.scalar(
            select(AutoTaskRequest).where(
                AutoTaskRequest.task_id == "t",
                AutoTaskRequest.purpose == "COMPLETION",
            )
        )
        assert completion is not None
        assert completion.operation == "sorting.task.completion_confirm@v1"


async def test_bin_pick_failed_keeps_exception_recovery_path(outbound_host):
    host = outbound_host
    _enable_exception_notify(host)
    _, plate_id, pick_code = await _start_outbound_bin(host)

    assert (
        await host.arm_result(pick_code, status="FAILED", empty="PICK_FAILED")
    ).status_code == 200
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
        assert plate.pending
        assert plate.physical_closure_basis is None
        assert await session.scalar(
            select(EcsCommand.command_code).where(
                EcsCommand.task_type == "EXCEPTION_NOTIFY",
                EcsCommand.call_key.like(f"%{pick_code}"),
            )
        )
        assert not await session.scalar(
            select(AutoOutboundDecisionRound.id).where(
                AutoOutboundDecisionRound.plate_id == plate_id,
                AutoOutboundDecisionRound.purpose == "EMPTY_DECIDE",
            )
        )


async def test_bin_scan_correction_supersedes_consumed_wait(outbound_host):
    host = outbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
    await host.settle(
        "outbound.bin.work_plan@v1",
        dict(
            result="READY",
            cell_id="C1",
            cell_index=1,
            bin_type=8,
            reel_layer=2,
            reel_thickness=15.3,
            size_inch=7,
            reel_diameter=179,
        ),
    )
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        plate = await session.scalar(select(AutoOutboundPlate))
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=40)
        pick_code = plate.pick_command_code

    assert (await host.arm_result(pick_code)).status_code == 200
    assert (await host.platform_scan(pick_code, thickness_mm=45)).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=50)

    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(result="WAIT", retry_after_ms=100),
    )
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=60)
        old = (
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.plate_id == plate.id)
                .order_by(AutoOutboundDecisionRound.id)
            )
        ).all()
        assert len(old) == 1 and not old[0].unresolved

    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=160)
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(result="WAIT", retry_after_ms=100),
    )
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=260)
        old = (
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.plate_id == plate.id)
                .order_by(AutoOutboundDecisionRound.id)
            )
        ).all()
        assert len(old) == 2 and all(not item.unresolved for item in old)

    assert (
        await host.platform_scan(
            pick_code, barcode="corrected", timestamp=301, scan_revision=2, thickness_mm=10
        )
    ).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=70)
        rounds = (
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.plate_id == plate.id)
                .order_by(AutoOutboundDecisionRound.id)
            )
        ).all()
        assert [item.stage_key for item in rounds] == [
            f"plate:{plate.id}:material",
            f"plate:{plate.id}:material",
            f"plate:{plate.id}:material:scan:2",
        ]
        assert [item.round_no for item in rounds] == [1, 2, 1]
        assert [item.request_data["thickness_mm"] for item in rounds] == [45, 45, 10]
        assert rounds[0].unresolved is False
        assert rounds[1].unresolved is False
        assert rounds[2].unresolved is True
        current_plate = await session.get(AutoOutboundPlate, plate.id)
        assert current_plate.source_arrival_snapshot["pick_command"]["platform_scan_revision"] == 2
        assert (
            current_plate.source_arrival_snapshot["pick_command"]["platform_scan_thickness_mm"]
            == 10
        )

    # A round created before the snapshot fix can still have the old thickness.
    async with host.factory.begin() as session:
        current_plate = await session.get(AutoOutboundPlate, plate.id)
        snapshot = current_plate.source_arrival_snapshot
        current_plate.source_arrival_snapshot = {
            **snapshot,
            "pick_command": {
                **snapshot["pick_command"],
                "platform_scan_thickness_mm": 45,
            },
        }

    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="ACCEPT",
            target_locator=dict(
                type="RACK_SLOT",
                rack_id="target",
                rack_face="A",
                slot_id="S1",
                rack_layer=3,
                rack_column=4,
            ),
        ),
    )
    async with host.factory.begin() as session:
        current_plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=plate.id, now_ms=200
        )
        assert current_plate.final_decision_round_id == rounds[2].id
        assert current_plate.put_command_code
        command = await session.scalar(
            select(EcsCommand).where(EcsCommand.command_code == current_plate.put_command_code)
        )
        line = await session.get(WorkLine, 1)
        assert command.device_code == line.device_bindings["RACK_ARM"]
        assert command.task_type == "PICK_AND_PUT"
        raw = json.loads(command.request_wire)
        assert raw["params"]["source"]["location_type"] == "SCAN_PLATFORM"
        assert raw["params"]["target"]["location_type"] == "FIVE_LAYER_RACK"

    rejected = await host.platform_scan(
        pick_code, barcode="late-correction", timestamp=401, scan_revision=3, thickness_mm=12
    )
    assert rejected.status_code == 200
    assert rejected.diagnostic[0]["reason_code"] == "PLATFORM_SCAN_AFTER_PUT_MISMATCH"
    async with host.factory.begin() as session:
        rounds_after = (
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.plate_id == plate.id)
                .order_by(AutoOutboundDecisionRound.id)
            )
        ).all()
        current_plate = await session.get(AutoOutboundPlate, plate.id)
        assert len(rounds_after) == 3
        assert current_plate.put_command_code == command.command_code


async def test_bin_scan_revision_ignores_previous_unresolved_round(outbound_host):
    host = outbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
    await host.settle(
        "outbound.bin.work_plan@v1",
        dict(
            result="READY",
            cell_id="C1",
            cell_index=1,
            bin_type=8,
            reel_layer=2,
            reel_thickness=15.3,
            size_inch=7,
            reel_diameter=179,
        ),
    )
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        plate = await session.scalar(select(AutoOutboundPlate))
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=40)
        pick_code = plate.pick_command_code

    assert (await host.arm_result(pick_code)).status_code == 200
    assert (await host.platform_scan(pick_code, thickness_mm=45)).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=50)
        old = (
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.plate_id == plate.id)
                .order_by(AutoOutboundDecisionRound.id)
            )
        ).one()
        old_message = await session.get(ReliableMessage, old.message_id)
        assert old.unresolved
        assert old_message.pause_reason is None
        assert old_message.status == MessageStatus.PENDING

    assert (
        await host.platform_scan(
            pick_code, barcode="corrected", timestamp=101, scan_revision=2, thickness_mm=10
        )
    ).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=110)
        rounds = (
            await session.scalars(
                select(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.plate_id == plate.id)
                .order_by(AutoOutboundDecisionRound.id)
            )
        ).all()
        assert [item.stage_key for item in rounds] == [
            f"plate:{plate.id}:material",
            f"plate:{plate.id}:material:scan:2",
        ]
        assert all(item.unresolved for item in rounds)
        new = rounds[-1]

    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="ACCEPT",
            target_locator=dict(
                type="RACK_SLOT",
                rack_id="target",
                rack_face="A",
                slot_id="S1",
                rack_layer=3,
                rack_column=4,
            ),
        ),
        operation_id=new.operation_id,
    )
    async with host.factory.begin() as session:
        current = await host.outbound.advance(
            session, work_line_id=1, plate_id=plate.id, now_ms=120
        )
        assert current.final_decision_round_id == new.id
        assert current.put_command_code
        original_put = current.put_command_code
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="REJECT",
            business_exception_code="BARCODE_INVALID",
            source_disposition="CLOSE",
            ng_locator=dict(type="NG_ZONE", zone_code="NG"),
        ),
        operation_id=old.operation_id,
    )
    async with host.factory.begin() as session:
        current = await host.outbound.advance(
            session, work_line_id=1, plate_id=plate.id, now_ms=130
        )
        prior = await session.get(AutoOutboundDecisionRound, old.id)
        assert not prior.unresolved and prior.result == "REJECT"
        assert current.final_decision_round_id == new.id
        assert current.put_command_code == original_put and current.target_kind == "RACK_SLOT"


@pytest.mark.parametrize(
    "wait,disabled,cancel",
    [(False, False, False), (True, False, False), (False, True, False), (False, False, True)],
)
@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_original_bin_pick_put_report_survives_wait_and_disable(
    outbound_host, wait, disabled, cancel
):
    host = outbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=20
        )
    await host.settle(
        "outbound.bin.work_plan@v1",
        dict(
            result="READY",
            cell_id="C1",
            cell_index=1,
            bin_type=8,
            reel_layer=2,
            reel_thickness=15.3,
            size_inch=7,
            reel_diameter=179,
        ),
    )
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=30
        )
        plate = await session.scalar(select(AutoOutboundPlate))
        plate_id = plate.id
        if cancel:
            (await session.get(AutoTask, "t")).status = "CANCELLED"
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=35)
            assert plate.business_status == "CANCELLED" and not plate.pending
            assert plate.pick_command_code is None and plate.put_command_code is None
            return
        if disabled:
            line = await session.get(WorkLine, 1)
            bindings = line.device_bindings
            line.device_bindings = {k: v for k, v in bindings.items() if k != "PLATFORM_SCANNER"}
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=35)
            assert plate.pick_command_code is None
            line.device_bindings = bindings
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=40)
        assert plate.pick_command_code
        pick_code = plate.pick_command_code
        command = await session.scalar(
            select(EcsCommand).where(
                EcsCommand.command_code == pick_code,
            )
        )
        assert json.loads(command.request_wire)["params"]["source"]["reel_totalthickness"] == 30.6
        raw = json.loads(command.request_wire)
        assert raw["params"]["source"]["bin_type"] == "8"
        assert raw["params"]["source"]["reel_diameter"] == 7
        assert plate.source_params["reel_diameter"] == 179
    if wait:
        assert (await host.platform_scan(pick_code, thickness_mm=17.5)).status_code == 200
    else:
        assert (await host.arm_result(pick_code)).status_code == 200
        wrong_pick = await host.platform_scan("wrong-pick-command")
        assert wrong_pick.diagnostic[0]["reason_code"] == "PLATFORM_SCAN_PICK_NOT_FOUND"
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=45)
        assert not await session.scalar(
            select(AutoOutboundDecisionRound.id).where(
                AutoOutboundDecisionRound.purpose == "MATERIAL_DECIDE"
            )
        )
    if wait:
        assert (await host.arm_result(pick_code)).status_code == 200
    else:
        assert (await host.platform_scan(pick_code, thickness_mm=17.5)).status_code == 200
    assert (await host.platform_scan(pick_code, thickness_mm=17.5)).outcome == "duplicate"
    conflict = await host.platform_scan(pick_code, barcode="different")
    assert conflict.diagnostic[0]["reason_code"] == "PLATFORM_SCAN_CONFLICT"
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
        rounds = (
            await session.scalars(
                select(AutoOutboundDecisionRound).where(
                    AutoOutboundDecisionRound.purpose == "MATERIAL_DECIDE"
                )
            )
        ).all()
        assert len(rounds) == 1
        assert rounds[0].request_data["barcode"] == "原始料盘," * 60
        assert rounds[0].request_data["scanned_at"] == 88
        assert rounds[0].request_data["thickness_mm"] == 17.5
    if wait:
        await host.settle(
            "outbound.bin.material.decide@v1", dict(result="WAIT", retry_after_ms=100)
        )
        async with host.factory.begin() as session:
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=60)
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=159)
            assert (
                await session.scalar(
                    select(func.count())
                    .select_from(AutoOutboundDecisionRound)
                    .where(AutoOutboundDecisionRound.purpose == "MATERIAL_DECIDE")
                )
                == 1
            )
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=160)
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="ACCEPT",
            target_locator=dict(
                type="RACK_SLOT",
                rack_id="target",
                rack_face="A",
                slot_id="S1",
                rack_layer=3,
                rack_column=4,
            ),
        ),
    )
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=170)
        assert plate.put_command_code
        put_code = plate.put_command_code
        command = await session.scalar(
            select(EcsCommand).where(
                EcsCommand.command_code == put_code,
            )
        )
        raw = json.loads(command.request_wire)
        assert raw["params"]["target"]["reel_diameter"] == 7
        assert raw["params"]["target"]["rack_side"] == "A"
        if disabled:
            (await session.get(WorkLine, 1)).is_enabled = False
    await host.settle("outbound.bin.work_plan@v1", {"result": "NO_WORK"})
    assert (await host.arm_result(put_code, location=None)).status_code == 200
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        await host.work_plans.consume_bin(
            session, work_line_id=1, arrival_id=work.arrival_id, now_ms=179
        )
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=180)
        assert plate.report_message_id
        assert plate.report_data["occurred_at"] == 99
        ports = AutoRackPorts(host.dispatch, outbound=host.outbound)
        demand, handoff = await ports.facts(session, job_id=plate.target_rack_job_id)
        assert demand.state == "CONTINUE"
        assert handoff.state == "CLEAR"
        assert plate.report_data["source_locator"] == dict(
            type="BIN_CELL", bin_code="A000000001", cell_id="C1"
        )
        assert not await host.outbound.closed(session, plate)
    await host.settle("outbound.material.movement_report@v1", {}, "RECORDED")
    async with host.factory.begin() as session:
        original = await session.get(AutoOutboundPlate, plate_id)
        assert not await host.outbound.closed(session, original)
        snapshot = original.source_arrival_snapshot
        command = snapshot["put_command"]
        params = command["params"]
        original.source_arrival_snapshot = {
            **snapshot,
            "put_command": {
                **command,
                "params": {**params, "target": {**params["target"], "reel_diameter": 15}},
            },
        }
        await host.outbound.advance_report(session, plate_id=plate_id, now_ms=189)
        assert original.report_consumed_at_ms is None
        assert not await host.outbound.closed(session, original)
        original.source_arrival_snapshot = snapshot
        plate = await host.outbound.advance_report(session, plate_id=plate_id, now_ms=190)
        assert await host.outbound.closed(session, plate)
        assert not plate.pending
        work = await session.get(AutoBinWork, host.work_id)
        assert await host.outbound.bin_closed(session, work)
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=200)
        assert await session.scalar(select(func.count()).select_from(EcsCommand)) == 2


@pytest.mark.parametrize(
    "case", ["rejected", "mismatch", "recorded", "in_flight", "rollback", "pending_plan"]
)
async def test_rejected_ng_report_can_be_manually_overridden_to_resume(decided_outbound, case):
    from app.businesses.smt_auto.service import SmtAutoService
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = decided_outbound
    flow = TaskFlow(host.requests, roller=host.roller, outbound=host.outbound)
    service = SimpleNamespace(
        outbound=host.outbound, task_flow=flow, dispatch=host.dispatch, roller=host.roller
    )

    async def recover(session):
        return await SmtAutoService.force_ng_and_resume(
            service,
            session,
            task_id="t",
            bin_work_id=host.work_id,
            operator=1,
            reason="WMS rejected NG",
            now_ms=80,
        )

    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="REJECT",
            source_disposition="CONTINUE",
            business_exception_code="BARCODE_INVALID",
            ng_locator=dict(type="NG_ZONE", zone_code="MATERIAL_NG_01"),
        ),
    )
    if case != "pending_plan":
        await host.settle("outbound.bin.work_plan@v1", ready_bin())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        code = plate.put_command_code
    await host.arm_result(code)
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=70
        )
        assert plate.report_data["to_locator"]["type"] == "NG_ZONE"
        assert plate.business_exception_code == "BARCODE_INVALID"
        assert plate.decision_state == "REJECTED" and plate.target_kind == "NG_ZONE"
        assert plate.execution_state == "PUT_SUCCEEDED"
        assert plate.business_status == "OPEN" and plate.report_state == "PENDING"
        mid = plate.report_message_id
    with pytest.raises(ValueError):
        async with host.factory.begin() as session:
            await recover(session)
    store = MessageStore(host.factory, records=history_records)
    (claim,) = await store.claim(1, host.requests.outbox.targets)
    assert claim.message_id == mid
    if case == "recorded":
        wire = json.dumps(
            dict(operation_id=plate.report_operation_id, code="RECORDED", timestamp=76, data={})
        ).encode()
        reply = HttpResult(DeliveryState.HTTP_RESPONSE_COMPLETE, None, 200, (), wire)
        verdict = ADAPTERS[FACTS_PROTOCOL].classify_response(claim.message, reply)
        assert await store.finish(
            claim, AttemptOutcome(MessageStatus.DONE, result=reply, verdict=verdict)
        )
        with pytest.raises(ValueError):
            async with host.factory.begin() as session:
                await recover(session)
        return
    wire = json.dumps(
        dict(
            operation_id="wrong" if case == "mismatch" else plate.report_operation_id,
            timestamp=76,
            code="REJECTED",
            data=dict(reason_code="BUSINESS_REJECTED"),
        )
    ).encode()
    reply = HttpResult(DeliveryState.HTTP_RESPONSE_COMPLETE, None, 422, (), wire)
    verdict = ADAPTERS[FACTS_PROTOCOL].classify_response(claim.message, reply)
    assert await store.finish(
        claim,
        AttemptOutcome(
            MessageStatus.PENDING,
            result=reply,
            verdict=verdict,
            next_attempt_at=host.requests.clock(),
            delivery_uncertain=True,
        ),
    )
    if case == "in_flight":
        assert await store.claim(1, host.requests.outbox.targets)
    if case in ("mismatch", "in_flight"):
        with pytest.raises(ValueError):
            async with host.factory.begin() as session:
                await recover(session)
        return
    if case == "pending_plan":
        with pytest.raises(ValueError, match="未完成计划"):
            async with host.factory.begin() as session:
                await recover(session)
        async with host.factory() as session:
            assert (await session.get(AutoBinWork, host.work_id)).release_command_code is None
            assert (await session.get(ReliableMessage, mid)).status == "PENDING"
        return
    if case == "rollback":
        with pytest.raises(RuntimeError, match="abort"):
            async with host.factory.begin() as session:
                await recover(session)
                raise RuntimeError("abort")
        async with host.factory() as session:
            assert (await session.get(ReliableMessage, mid)).status == "PENDING"
            assert (await session.get(AutoBinWork, host.work_id)).release_command_code is None
            assert (await session.get(AutoOutboundPlate, host.plate_id)).pending
        return
    async with host.factory.begin() as session:
        plate = await host.outbound.advance_report(session, plate_id=host.plate_id, now_ms=79)
        assert plate.pending and not await host.outbound.closed(session, plate)
        result = await recover(session)
        assert not result["idempotent"] and result["release_state"] == "RELEASING"
        work = await session.get(AutoBinWork, host.work_id)
        command = work.release_command_code
        assert command and work.pending
        passage = await host.roller.original_record(session, "bin_passage", work.arrival_id)
        assert passage["bin_route"] == "NG"
        assert not plate.pending and plate.report_response is None
        assert work.terminal_basis["reports"][0]["http_status"] == 422
    async with host.factory.begin() as session:
        assert (await recover(session))["idempotent"]
        assert (await session.get(AutoBinWork, host.work_id)).release_command_code == command
        msg = await session.get(ReliableMessage, mid)
        assert msg.status == "ABANDONED" and msg.last_response_wire == wire
    await host.result(command)
    async with host.factory.begin() as session:
        assert (
            await flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=110
            )
            == "RELEASED"
        )
        assert (await recover(session))["release_state"] == "RELEASED"
        assert not await session.scalar(
            select(AutoOutboundDecisionRound.id).where(
                AutoOutboundDecisionRound.purpose == "WORK_PLAN",
                AutoOutboundDecisionRound.unresolved,
            )
        )
        assert await session.scalar(select(func.count()).select_from(AutoOutboundPlate)) == 1
        assert (await session.get(AutoTask, "t")).status == "EXECUTING"
    other = await host.scan(timestamp=120, bin_code="A000000002-C")
    async with host.factory.begin() as session:
        plan = await host.work_plans.start_bin(
            session, work_line_id=1, arrival_id=other.arrival_id, now_ms=125
        )
        assert plan.request_data["bin_code"] == "A000000002"


def periodic_service(host):
    from app.businesses.smt_auto.service import SmtAutoService

    return SmtAutoService(replace(host.dispatch.capabilities, ecs=host.ecs))


async def test_only_original_pick_wait_can_pause_the_bin_and_task(outbound_host):
    host = outbound_host
    check = periodic_service(host).periodic_terminal
    assert not await check()
    _, plate_id, pick = await _start_outbound_bin(host)
    await host.arm_ack(pick)
    assert await check()
    async with host.factory.begin() as session:
        plate = await session.get(AutoOutboundPlate, plate_id)
        assert plate.pending and plate.pick_command_code == pick
        assert (await session.get(AutoBinWork, host.work_id)).pending
        task = await session.get(AutoTask, plate.task_id)
        assert task.status == "EXECUTING"
        task.confirmation_next_check_at_ms = 4_000_000_000_000
    assert not await check()
    async with host.factory.begin() as session:
        (await session.get(AutoTask, "t")).confirmation_next_check_at_ms = None
        (await session.get(AutoBinWork, host.work_id)).normal_plan_due = True
    assert not await check()
    async with host.factory.begin() as session:
        (await session.get(AutoBinWork, host.work_id)).normal_plan_due = False
    assert await check()
    assert (await host.arm_result(pick, scan=True)).status_code == 200
    assert not await check()


@pytest.mark.parametrize("acked", [False, True])
@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("ng", [False, True])
async def test_successor_pick_does_not_wait_for_put_ack(decided_outbound, acked, ng):
    host = decided_outbound
    check = periodic_service(host).periodic_terminal
    decision = (
        dict(
            result="REJECT",
            source_disposition="CONTINUE",
            business_exception_code="BARCODE_INVALID",
            ng_locator=dict(type="NG_ZONE", zone_code="MATERIAL_NG_01"),
        )
        if ng
        else accepted_target()
    )
    await host.settle("outbound.bin.material.decide@v1", decision)
    async with host.factory.begin() as session:
        first = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        put = first.put_command_code
    await host.settle("outbound.bin.work_plan@v1", ready_bin())
    if acked:
        await host.arm_ack(put)
    assert not await check()
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=70)
        second = await session.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
        assert second and not second.pick_command_code
    assert not await check()
    async with host.factory.begin() as session:
        second = await host.outbound.advance(session, work_line_id=1, plate_id=second.id, now_ms=80)
        assert second.source_arrival_snapshot["pick_command"]["platform_handoff"]["code"] == put
        assert second.pick_command_code and second.pick_command_code != put
        assert (
            second.source_arrival_snapshot["pick_command"]["platform_handoff"]["device_code"]
            == first.source_arrival_snapshot["put_command"]["device_code"]
        )
        assert (await session.get(AutoOutboundPlate, host.plate_id)).put_result_ref is None
    if not acked:
        await host.arm_ack(put)
    await host.arm_ack(second.pick_command_code)
    assert await check()
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        work.next_check_at_ms = 4_000_000_000_000
    assert not await check()
    async with host.factory.begin() as session:
        (await session.get(AutoBinWork, host.work_id)).next_check_at_ms = None
    assert await check()
    assert (await host.arm_result(put)).status_code == 200
    assert not await check()


@pytest.mark.parametrize("outbound_host", [("ARM02", "ARM01", "NO_BIN")], indirect=True)
async def test_supply_wait_rechecks_capacity_and_original_rack_result(outbound_host, monkeypatch):
    from unittest.mock import AsyncMock

    from app.businesses._components.bin_roller.ports import (
        RollerWorkRef,
        SourceFaceRef,
        SupplyChange,
    )
    from app.businesses.smt_auto.models import AutoSupplyMember

    host = outbound_host
    service = periodic_service(host)

    async def paused_with_uncertain_delivery(task_id):
        read = service.capabilities.transport.get_result

        async def uncertain(session, **identity):
            result = await read(session, **identity)
            if result.transport_task_id != task_id:
                return result
            return replace(
                result,
                submission_delivery_uncertain=True,
                closure="UNDETERMINED",
                closure_reason="DELIVERY_OR_RESULT_UNCERTAIN",
            )

        with monkeypatch.context() as patch:
            patch.setattr(service.capabilities.transport, "get_result", uncertain)
            return await service.periodic_terminal()

    async with host.factory.begin() as session:
        line = await session.get(WorkLine, 1)
        line.position_bindings = dict(
            line.position_bindings,
            FIVE_RACK="KT",
            INLET="I",
            OUTLET="O",
            INBOUND_LEFT="left",
            INBOUND_RIGHT="right",
        )
        session.add(WorkLinePosition(work_line_id=1, position_code="KT", capacity=1))
        plan = await session.scalar(select(AutoTaskInput))
        racks = ["rack-one", "rack-two"]
        plan.effective_request = dict(
            plan.effective_request,
            added_bin_source_racks=[dict(rack_id=r, rack_face=["A"]) for r in racks],
        )
        for i, rack in enumerate(racks):
            session.add(
                AutoSupplyMember(
                    task_id="t",
                    plan_input_id=plan.id,
                    plan_revision=1,
                    rack_id=rack,
                    rack_face="A",
                    rack_array_index=i,
                    face_array_index=0,
                    supply_change_id="plan",
                )
            )
        await service.roller.apply_supply_change(
            session,
            SupplyChange(1, "t", "plan", tuple(SourceFaceRef(1, r, "A") for r in racks), ()),
        )
    assert not await service.periodic_terminal()
    async with host.factory.begin() as session:
        for face in await service.roller.pending_snapshot_ids(session, kind="FACE", after_id=None):
            await service.roller.advance(session, RollerWorkRef("FACE", face))
        jobs = await service.dispatch.jobs(
            session, work_line_id=1, source_kinds=("ROLLER_ORDINARY",)
        )
        (entry,) = [j.actions[0] for j in jobs if j.actions]
        assert len(jobs) == 2
        await respond(
            session,
            entry.submit_operation_id,
            202,
            "RECEIVED",
            dict(transport_task_id=entry.transport_task_id),
        )
    assert await service.periodic_terminal()
    enter_paused = await paused_with_uncertain_delivery(entry.transport_task_id)
    async with host.factory.begin() as session:
        (
            await session.scalar(
                select(WorkLinePosition).where(WorkLinePosition.position_code == "KT")
            )
        ).capacity = 2
    assert not await service.periodic_terminal()
    async with host.factory.begin() as session:
        (
            await session.scalar(
                select(WorkLinePosition).where(WorkLinePosition.position_code == "KT")
            )
        ).capacity = 1
        await apply_outcome(
            session, entry, "SUCCEEDED", point="KT", rack_id="rack-one", arrival_face="A"
        )
    assert not await service.periodic_terminal()

    # Arrival enables feed, then only the original BIN_MOVE result may advance it.
    monkeypatch.setattr(
        host.requests, "send", AsyncMock(return_value=SimpleNamespace(message_id=888))
    )

    async def decision(session, **identity):
        return SimpleNamespace(
            **identity,
            availability="FOUND",
            response_state="VALID",
            http_status=200,
            response_code="DECIDED",
            response_data=dict(
                result="READY",
                bins=[
                    dict(
                        bin_code="A000000001",
                        source_locator=dict(
                            type="RACK_BIN_SLOT", rack_id="rack-one", rack_face="A", slot_id="S1"
                        ),
                    )
                ],
            ),
        )

    monkeypatch.setattr(host.requests, "get_result", decision)
    async with host.factory.begin() as session:
        await service.roller.advance(session, RollerWorkRef("FACE", entry.source_ref))
        face = await service.roller.original_record(session, "face_work", entry.source_ref)
        assert face["phase"] == "FEED_MOVE"
        move = await service.capabilities.transport.get_result(
            session,
            transport_task_id=face["current_transport_task_id"],
            client_request_id=face["current_client_request_id"],
            caller=entry.caller,
        )
        await respond(
            session,
            move.operation_id,
            202,
            "RECEIVED",
            dict(transport_task_id=move.transport_task_id),
        )
    assert await service.periodic_terminal()
    move_paused = await paused_with_uncertain_delivery(move.transport_task_id)
    assert (enter_paused, move_paused) == (False, False)
    reader = service.capabilities.transport.get_result

    async def updated(session, **identity):
        result = await reader(session, **identity)
        if result.transport_task_id == move.transport_task_id:
            return replace(result, has_pending_outcome=True)
        return result

    monkeypatch.setattr(service.capabilities.transport, "get_result", updated)
    assert not await service.periodic_terminal()


@pytest.mark.parametrize("outbound_host", [("ARM02", "ARM01", "NO_TARGET")], indirect=True)
async def test_accepted_scan2_release_wait_retains_original_until_result(outbound_host):
    host = outbound_host
    service = periodic_service(host)
    async with host.factory.begin() as session:
        (await session.get(AutoTask, "t")).status = "COMPLETED"
        await session.delete(await session.get(AutoBinWork, host.work_id))
    work = await host.scan(timestamp=55, bin_code="A000000099-C")
    assert work.association == "NO_TASK"
    async with host.factory.begin() as session:
        assert (
            await service.task_flow.start_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=60
            )
            == "RELEASING"
        )
        code = (await session.get(AutoBinWork, work.id)).release_command_code
    await host.arm_ack(code)
    assert await service.periodic_terminal()
    assert (await host.result(code)).status_code == 200
    assert not await service.periodic_terminal()
    async with host.factory.begin() as session:
        assert (
            await service.task_flow.consume_release(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=70
            )
            == "RELEASED"
        )
        assert (await session.get(AutoBinWork, work.id)).release_command_code == code


async def test_target_recheck_cannot_issue_exception_for_previous_put(
    decided_outbound, monkeypatch
):
    from unittest.mock import AsyncMock

    host = decided_outbound
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        put = plate.put_command_code
    assert (await host.arm_result(put, status="FAILED", empty="PUT_FAILED")).status_code == 200
    async with host.factory.begin() as session:
        # Historical actions no longer selected for work still participate in rack facts.
        (await session.get(AutoOutboundPlate, host.plate_id)).pending = False
        (await session.get(AutoBinWork, host.work_id)).pending = False
    create = AsyncMock(side_effect=AssertionError("read-only recheck cannot send ECS commands"))
    monkeypatch.setattr(host.ecs, "create", create)
    assert not await periodic_service(host).periodic_terminal()
    create.assert_not_awaited()


@pytest.mark.parametrize("next_result", ["NO_WORK", "READY", "WAIT"])
async def test_invalid_bin_ready_rechecks_original_arrival(decided_outbound, next_result):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = decided_outbound
    operation = "outbound.bin.work_plan@v1"
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        put = plate.put_command_code
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
    await host.arm_result(put, location=None)
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=host.plate_id, now_ms=70)
    await host.settle("outbound.material.movement_report@v1", {}, "RECORDED")
    bad = dict(result="READY", cell_id="C1", bin_type=3, cell_index=1, reel_layer=0, size_inch=0)
    await host.settle(operation, bad)
    async with host.factory.begin() as session:
        await host.outbound.advance_report(session, plate_id=host.plate_id, now_ms=80)
        old = await consume_bin_plan(host, session, now_ms=100)
        assert not old.unresolved and old.response_snapshot["data"] == bad
        assert await session.scalar(select(func.count()).select_from(AutoOutboundPlate)) == 1
        assert (await host.work_plans.start_bin(session, **args, now_ms=10099)).id == old.id
        new = await host.work_plans.start_bin(session, **args, now_ms=10100)
        assert new.operation_id != old.operation_id and new.request_data == old.request_data
        assert new.previous_round_id == old.id and new.normal_continuation
        assert (await host.work_plans.start_bin(session, **args, now_ms=10101)).id == new.id
    if next_result == "WAIT":
        await host.settle(operation, dict(result="WAIT", retry_after_ms=500))
        async with host.factory.begin() as session:
            wait = await consume_bin_plan(host, session, now_ms=10200)
            assert wait.next_eligible_at_ms == 10700
            await host.work_plans.start_bin(session, **args, now_ms=10700)
    await host.settle(operation, {"result": "NO_WORK"} if next_result == "NO_WORK" else ready_bin())
    async with host.factory.begin() as session:
        plan = await consume_bin_plan(host, session, now_ms=11000)
        if next_result == "NO_WORK":
            flow = TaskFlow(
                host.requests, roller=host.roller, dispatch=host.dispatch, outbound=host.outbound
            )
            assert await flow.start_release(session, **args, now_ms=11001) == "RELEASING"
        else:
            plate = await session.scalar(
                select(AutoOutboundPlate).where(AutoOutboundPlate.grant_round_id == plan.id)
            )
            await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=11001)
            assert plate.pick_command_code


async def test_invalid_bin_ready_stops_after_five_rechecks(outbound_host):
    host = outbound_host
    now = 20
    for delay in (10000, 30000, 60000, 120000, 300000, None):
        async with host.factory.begin() as session:
            work = await session.get(AutoBinWork, host.work_id)
            args = dict(work_line_id=1, arrival_id=work.arrival_id)
            await host.work_plans.start_bin(session, **args, now_ms=now)
        await host.settle("outbound.bin.work_plan@v1", {**ready_bin(), "size_inch": 0})
        async with host.factory.begin() as session:
            plan = await consume_bin_plan(host, session, now_ms=now)
            assert not await session.scalar(select(AutoOutboundPlate.id))
            if delay:
                now += delay
                assert plan.next_eligible_at_ms == now
            else:
                assert plan.next_eligible_at_ms is None
                await host.work_plans.start_bin(session, **args, now_ms=now + 999999)
                assert (
                    await session.scalar(
                        select(func.count()).select_from(AutoOutboundDecisionRound)
                    )
                    == 6
                )
                assert (await session.get(AutoBinWork, host.work_id)).production_hold_reason


@pytest.mark.parametrize("missing", ["reel_thickness", "size_inch"])
async def test_invalid_bin_ready_then_no_work_releases_without_pick(outbound_host, missing):
    from app.businesses.smt_auto.task_flow import TaskFlow

    host = outbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
        await host.work_plans.start_bin(session, **args, now_ms=20)
    bad = ready_bin()
    del bad[missing]
    await host.settle("outbound.bin.work_plan@v1", bad)
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=30)
        await host.work_plans.start_bin(session, **args, now_ms=10030)
    await host.settle("outbound.bin.work_plan@v1", dict(result="NO_WORK"))
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=10040)
        flow = TaskFlow(
            host.requests, roller=host.roller, dispatch=host.dispatch, outbound=host.outbound
        )
        assert await flow.start_release(session, **args, now_ms=10041) == "RELEASING"
        assert not await session.scalar(select(AutoOutboundPlate.id))


async def test_bin_pick_empty_consumes_source_done_on_periodic_scan(outbound_host):
    host = outbound_host
    _enable_exception_notify(host)
    _, plate_id, pick_code = await _start_outbound_bin(host)
    assert (await host.arm_result(pick_code, status="FAILED", empty=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
        line = await session.get(WorkLine, 1)
        line.position_bindings = dict(line.position_bindings, INBOUND_LEFT="P", INBOUND_RIGHT="Q")

    service = periodic_service(host)
    await service.scan_pending()
    async with host.factory() as session:
        work = await session.get(AutoBinWork, host.work_id)
        assert work.release_command_code is None

    await host.settle("outbound.source.empty_decide@v1", {"result": "SOURCE_DONE"})
    await service.scan_pending()
    async with host.factory() as session:
        plate = await session.get(AutoOutboundPlate, plate_id)
        assert plate.pending is False
        assert plate.business_status == "COMPLETED" and plate.completed_at_ms
        assert plate.source_closed_basis is not None
        assert plate.source_closed_basis["kind"] == "SOURCE_DONE"
        decision = await session.get(AutoOutboundDecisionRound, plate.final_decision_round_id)
        assert decision.consumed_at_ms is not None
        assert not decision.unresolved

    await service.scan_pending()
    async with host.factory() as session:
        work = await session.get(AutoBinWork, host.work_id)
        assert work.release_command_code
        assert work.terminal_basis["bin_route"] == "NG"
        rounds = await session.scalars(
            select(AutoOutboundDecisionRound).where(
                AutoOutboundDecisionRound.plate_id == plate_id,
                AutoOutboundDecisionRound.purpose == "EMPTY_DECIDE",
            )
        )
        assert len(rounds.all()) == 1


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_next_pick_can_start_while_prior_decision_is_in_flight(decided_outbound):
    host = decided_outbound
    await host.settle("outbound.bin.work_plan@v1", ready_bin())
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=51)
        second = await session.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
        first = await session.get(AutoOutboundPlate, host.plate_id)
        assert first.decision_state == "PENDING" and first.put_command_code is None
        await host.outbound.advance(session, work_line_id=1, plate_id=second.id, now_ms=52)
        assert second.pick_command_code and second.pick_state == "PENDING"
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        first = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=53
        )
        assert first.put_command_code and first.put_command_code != second.pick_command_code
        assert first.target_kind == "RACK_SLOT" and first.execution_state == "PUTTING"
        assert (
            await session.scalar(
                select(func.count())
                .select_from(AutoOutboundDecisionRound)
                .where(AutoOutboundDecisionRound.purpose == "WORK_PLAN")
            )
            == 2
        )


async def test_periodic_keeps_deferred_work_alive(outbound_host):
    host = outbound_host
    async with host.factory.begin() as session:
        (await session.get(AutoTask, "t")).next_check_at_ms = 4_000_000_000_000
        (await session.get(AutoBinWork, host.work_id)).next_check_at_ms = 4_000_000_000_000
    assert not await periodic_service(host).periodic_terminal()


@pytest.mark.parametrize("decided_outbound", ["noread"], indirect=True)
async def test_first_read_after_no_read_requests_one_successor_plan(decided_outbound):
    host = decided_outbound
    async with host.factory() as session:
        plate = await session.get(AutoOutboundPlate, host.plate_id)
        assert plate.decision_operation_id is None
    scan = await host.platform_scan(
        plate.pick_command_code, barcode="confirmed", timestamp=101, scan_revision=2
    )
    assert scan.status_code == 200
    async with host.factory.begin() as session:
        for now in (102, 103):
            plate = await host.outbound.advance(
                session, work_line_id=1, plate_id=plate.id, now_ms=now
            )
        assert plate.decision_operation_id and plate.barcode == "confirmed"
        plans = await session.scalars(
            select(AutoOutboundDecisionRound).where(
                AutoOutboundDecisionRound.purpose == "WORK_PLAN",
                AutoOutboundDecisionRound.trigger_plate_id == plate.id,
            )
        )
        assert plans.one().unresolved
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=104)
        assert plate.put_command_code


async def test_scan_after_final_accept_preserves_target_while_waiting_for_rack(decided_outbound):
    host = decided_outbound
    await host.settle(
        "outbound.bin.material.decide@v1", accepted_target(rack_id="other", preparation="REPLACE")
    )
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.final_decision_round_id and not plate.put_command_code
    scan = await host.platform_scan(
        plate.pick_command_code, barcode="confirmed", timestamp=101, scan_revision=2
    )
    assert scan.status_code == 200 and scan.diagnostic
    async with host.factory.begin() as session:
        current = await host.outbound.advance(
            session, work_line_id=1, plate_id=plate.id, now_ms=102
        )
        assert (
            current.final_decision_round_id
            == current.current_decision_round_id
            == plate.final_decision_round_id
        )
        assert current.barcode == plate.barcode and current.target_rack_id == "other"
        assert not current.source_arrival_snapshot.get("pending_platform_scan")
        assert current.decision_attempt_count == 1


@pytest.mark.parametrize(
    "phase", ["ready_before_close", "wait_then_ready", "put_pending", "report_pending", "cancelled"]
)
async def test_close_blocks_same_cell_pick_before_ng_report(decided_outbound, phase):
    host = decided_outbound
    if phase == "wait_then_ready":
        await host.settle("outbound.bin.work_plan@v1", dict(result="WAIT", retry_after_ms=1))
        async with host.factory.begin() as session:
            await consume_bin_plan(host, session, now_ms=51)
            work = await session.get(AutoBinWork, host.work_id)
            await host.work_plans.start_bin(
                session, work_line_id=1, arrival_id=work.arrival_id, now_ms=52
            )
    if phase == "ready_before_close":
        await host.settle("outbound.bin.work_plan@v1", ready_bin("C1", 1))
        async with host.factory.begin() as session:
            await consume_bin_plan(host, session, now_ms=55)
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="REJECT",
            source_disposition="CLOSE",
            business_exception_code="BARCODE_INVALID",
            ng_locator=dict(type="NG_ZONE", zone_code="MATERIAL_NG_01"),
        ),
    )
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.source_disposition == "CLOSE" and plate.put_command_code
        if phase == "cancelled":
            from app.businesses._components.sorting_task.ports import ForceCloseRequest
            from app.businesses.smt_auto.task_service import AutoTaskService

            await AutoTaskService().force_close_task(
                session,
                ForceCloseRequest(
                    task_id="t", reason="manual", source="test", operator="tester", evidence={}
                ),
            )
    if phase == "report_pending":
        await host.arm_result(plate.put_command_code)
        async with host.factory.begin() as session:
            plate = await host.outbound.advance(
                session, work_line_id=1, plate_id=plate.id, now_ms=65
            )
            assert plate.report_message_id and plate.report_consumed_at_ms is None
    if phase != "ready_before_close":
        await host.settle("outbound.bin.work_plan@v1", ready_bin("C1", 1))
    async with host.factory.begin() as session:
        plan = await consume_bin_plan(host, session, now_ms=70)
        if phase == "cancelled":
            assert not plan.unresolved and plan.response_snapshot["data"] == ready_bin("C1", 1)
            assert not (await session.get(AutoBinWork, host.work_id)).pending
        child = await session.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
        if phase == "ready_before_close":
            assert child is not None
            await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=80)
            assert not child.pick_command_code
        else:
            assert child is None
    if phase not in ("ready_before_close", "put_pending", "wait_then_ready"):
        return
    await host.arm_result(plate.put_command_code)
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=85)
        assert plate.report_message_id
    await host.settle("outbound.material.movement_report@v1", {}, "RECORDED")
    async with host.factory.begin() as session:
        await host.outbound.advance_report(session, plate_id=plate.id, now_ms=88)
        for now in (90, 100, 110):
            await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=now)
            await consume_bin_plan(host, session, now_ms=now)
            if child:
                await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=now)
        rounds = (
            await session.execute(
                select(
                    AutoOutboundDecisionRound.purpose,
                    AutoOutboundDecisionRound.unresolved,
                    AutoOutboundDecisionRound.trigger_plate_id,
                )
            )
        ).all()
        assert sum(r.purpose == "WORK_PLAN" and r.unresolved for r in rounds) == 1, rounds
        assert sum(r.purpose == "WORK_PLAN" for r in rounds) == (
            4 if phase == "wait_then_ready" else 3
        ), rounds
        if child:
            assert not child.pending and not child.pick_command_code
    await host.settle("outbound.bin.work_plan@v1", {"result": "NO_WORK"})
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=120)
        work = await session.get(AutoBinWork, host.work_id)
        assert await host.outbound.bin_closed(session, work)


@pytest.mark.parametrize("direction_host", ["sqlite", "postgres"], indirect=True)
async def test_bin_empty_retry_grants_exactly_one_pick_on_the_original_source(outbound_host):
    host = outbound_host
    _, plate_id, pick_code = await _start_outbound_bin(host)
    assert (await host.arm_result(pick_code, status="FAILED", empty=True)).status_code == 200
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
    await host.settle("outbound.source.empty_decide@v1", {"result": "WAIT", "retry_after_ms": 2})
    async with host.factory.begin() as session:
        for now in (51, 52, 53):
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=now)
        assert await session.scalar(select(func.count()).select_from(AutoOutboundPlate)) == 1
    await host.settle(
        "outbound.source.empty_decide@v1", {"result": "RETRY", "detailMessage": "retry once"}
    )
    async with host.factory.begin() as session:
        for now in (60, 70):
            plate = await host.outbound.advance(
                session, work_line_id=1, plate_id=plate_id, now_ms=now
            )
        assert plate.business_status == "COMPLETED" and not plate.pending
        children = await session.scalars(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != plate.id)
        )
        child = children.one()
        assert child.grant_round_id == plate.final_decision_round_id
        assert child.source_locator == plate.source_locator
        assert child.grant_kind == "EMPTY_RETRY"
        await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=80)
        assert child.pick_command_code and child.pick_command_code != pick_code
        work = await session.get(AutoBinWork, host.work_id)
        assert work.terminal_basis is None and work.release_command_code is None


async def test_cancelled_put_drains_without_creating_report_or_holding_target(decided_outbound):
    from app.businesses.smt_auto.material_cancel import stop_materials

    host = decided_outbound
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.put_command_code and plate.target_rack_job_id
        await stop_materials(session, "t", 62, {"kind": "PLAN_MEMBERS", "operation_id": "stop"})
        assert not await host.outbound.target_reports_closed(
            session, job_id=plate.target_rack_job_id
        )
    await host.arm_result(plate.put_command_code)
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate.id, now_ms=63)
        assert plate.business_status == "CANCELLED" and not plate.pending
        assert plate.put_result_ref and not plate.report_message_id
        assert await host.outbound.target_reports_closed(session, job_id=plate.target_rack_job_id)


async def test_bin_ready_ignores_peer_metadata_and_preserves_original_evidence(outbound_host):
    host = outbound_host
    _, plate_id, code = await _start_outbound_bin(host, detailMessage="extra")
    assert code
    async with host.factory() as session:
        plate = await session.get(AutoOutboundPlate, plate_id)
        grant = await session.get(AutoOutboundDecisionRound, plate.grant_round_id)
        assert grant.response_snapshot["data"]["detailMessage"] == "extra"
        assert "detailMessage" not in plate.source_params


@pytest.mark.parametrize("put_first", [True, False])
@pytest.mark.parametrize("rotate", [True, False])
async def test_successor_decides_during_previous_put_but_waits_for_target(
    decided_outbound, put_first, rotate
):
    from app.businesses.smt_auto.outbound_racks import OutboundRacks

    host = decided_outbound

    async def start_put(now_ms):
        await host.settle("outbound.bin.material.decide@v1", accepted_target())
        async with host.factory.begin() as session:
            first = await host.outbound.advance(
                session, work_line_id=1, plate_id=host.plate_id, now_ms=now_ms
            )
            assert first.put_command_code
            return first.put_command_code

    if put_first:
        put_code = await start_put(60)
    await host.settle("outbound.bin.work_plan@v1", ready_bin())
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=61)
        child = await session.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
        await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=62)
        assert child.pick_command_code
    if not put_first:
        put_code = await start_put(63)
    await host.arm_result(child.pick_command_code, scan=True)
    async with host.factory.begin() as session:
        child = await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=70)
        assert child.decision_operation_id
    target = accepted_target(rack_face="B", preparation="ROTATE") if rotate else accepted_target()
    await host.settle("outbound.bin.material.decide@v1", target)
    async with host.factory.begin() as session:
        child = await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=71)
        assert child.final_decision_round_id and not child.put_command_code
        await OutboundRacks(host.outbound).advance(session, task_id="t", now_ms=72)
        assert not child.target_preparation_action_id
    await host.arm_result(put_code)
    async with host.factory.begin() as session:
        child = await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=73)
        if rotate:
            await OutboundRacks(host.outbound).advance(session, task_id="t", now_ms=74)
            assert child.target_preparation_action_id and not child.put_command_code
        else:
            assert child.put_command_code and child.put_command_code != put_code


async def test_cancelled_empty_pick_keeps_malformed_wait_unresolved(outbound_host):
    from app.businesses.smt_auto.material_cancel import stop_materials

    host = outbound_host
    _, plate_id, code = await _start_outbound_bin(host)
    await host.arm_result(code, status="FAILED", empty=True)
    async with host.factory.begin() as session:
        await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=50)
        await stop_materials(session, "t", 51, {"kind": "PLAN_MEMBERS", "operation_id": "stop"})
    await host.settle("outbound.source.empty_decide@v1", {"result": "WAIT"})
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=55)
        decision = await session.scalar(
            select(AutoOutboundDecisionRound).where(
                AutoOutboundDecisionRound.purpose == "EMPTY_DECIDE"
            )
        )
        assert decision.unresolved and plate.pending


async def test_put_waits_for_result_from_the_immediately_preceding_plate(decided_outbound):
    host = decided_outbound
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    async with host.factory.begin() as session:
        first = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
    await host.arm_ack(first.put_command_code)
    successors = []
    for index in (2, 3):
        now = 60 + index * 10
        await host.settle("outbound.bin.work_plan@v1", ready_bin(f"C{index}", index))
        async with host.factory.begin() as session:
            plan = await consume_bin_plan(host, session, now_ms=now)
            plate_id = await session.scalar(
                select(AutoOutboundPlate.id).where(AutoOutboundPlate.grant_round_id == plan.id)
            )
            plate = await host.outbound.advance(
                session, work_line_id=1, plate_id=plate_id, now_ms=now + 1
            )
            assert plate.pick_command_code
        await host.arm_result(plate.pick_command_code, scan=True)
        async with host.factory.begin() as session:
            await host.outbound.advance(session, work_line_id=1, plate_id=plate_id, now_ms=now + 2)
        await host.settle("outbound.bin.material.decide@v1", accepted_target())
        async with host.factory.begin() as session:
            plate = await host.outbound.advance(
                session, work_line_id=1, plate_id=plate_id, now_ms=now + 3
            )
            assert plate.final_decision_round_id and not plate.put_command_code
            successors.append(plate.id)
    second_id, third_id = successors
    await host.arm_result(first.put_command_code)
    async with host.factory.begin() as session:
        third = await host.outbound.advance(session, work_line_id=1, plate_id=third_id, now_ms=100)
        assert not third.put_command_code
        second = await host.outbound.advance(
            session, work_line_id=1, plate_id=second_id, now_ms=101
        )
        assert second.put_command_code
    await host.arm_result(second.put_command_code)
    async with host.factory.begin() as session:
        third = await host.outbound.advance(session, work_line_id=1, plate_id=third_id, now_ms=102)
        assert third.put_command_code and third.put_command_code != second.put_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("outbound_host", [("ARM02", "ARM01")], indirect=True)
async def test_sweep_dispatches_both_arms_before_put_result(decided_outbound):
    from app.businesses.smt_auto.service import SmtAutoService

    host = decided_outbound
    await host.settle("outbound.bin.work_plan@v1", ready_bin())
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=51)
        second = await session.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
        first = await session.get(AutoOutboundPlate, host.plate_id)
        first.next_check_at_ms = second.next_check_at_ms = None
    await host.settle("outbound.bin.material.decide@v1", accepted_target())
    service = SmtAutoService(host.dispatch.capabilities)
    service.outbound = host.outbound
    await service.scan_pending()
    async with host.factory.begin() as session:
        a, b = (
            await session.scalars(select(AutoOutboundPlate).order_by(AutoOutboundPlate.id))
        ).all()
        assert a.put_command_code and b.pick_command_code, (
            a.put_command_code,
            b.pick_command_code,
            a.next_check_at_ms,
            b.next_check_at_ms,
        )


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_target_replacement_is_not_blocked_by_next_ng_plate(decided_outbound):
    from app.businesses.smt_auto.models import (
        AutoOutboundSourceMember,
        AutoSupplyMember,
        AutoTaskInput,
    )

    host = decided_outbound

    await host.settle("outbound.bin.work_plan@v1", ready_bin())
    async with host.factory.begin() as session:
        await consume_bin_plan(host, session, now_ms=61)
        child = await session.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
        await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=62)
        assert child.pick_command_code
    await host.settle(
        "outbound.bin.material.decide@v1", accepted_target(rack_id="other", preparation="REPLACE")
    )
    async with host.factory.begin() as session:
        first = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=63
        )
        assert first.final_decision_round_id and not first.put_command_code
    await host.arm_result(child.pick_command_code, scan=True)
    async with host.factory.begin() as session:
        child = await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=70)
        assert child.decision_operation_id

    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="REJECT",
            source_disposition="CLOSE",
            business_exception_code="BARCODE_INVALID",
            ng_locator=dict(type="NG_ZONE", zone_code="MATERIAL_NG_01"),
        ),
    )
    async with host.factory.begin() as session:
        child = await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=71)
        assert child.final_decision_round_id and not child.put_command_code
        rows = {
            m: list(await session.scalars(select(m)))
            for m in (
                AutoTaskInput,
                AutoBinWork,
                AutoOutboundSourceMember,
                AutoSupplyMember,
                AutoOutboundPlate,
                AutoOutboundDecisionRound,
            )
        }
        (job,) = await host.dispatch.jobs(
            session, work_line_id=1, source_kinds=("AUTO_OUTBOUND_TARGET",)
        )
        assert await host.outbound.target_demand(session, job=job, rows=rows) == "NONE"


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
async def test_long_business_exception_code_routes_to_ng(decided_outbound):
    host = decided_outbound
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="REJECT",
            source_disposition="CLOSE",
            business_exception_code="x" * 65,
            ng_locator=dict(type="NG_ZONE", zone_code="MATERIAL_NG_01"),
        ),
    )
    async with host.factory.begin() as session:
        plate = await host.outbound.advance(
            session, work_line_id=1, plate_id=host.plate_id, now_ms=60
        )
        assert plate.put_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("extra", [{}, {"trace_id": "extra"}])
async def test_outbound_wait_accepts_extra_fields(outbound_host, extra):
    host = outbound_host
    async with host.factory.begin() as session:
        work = await session.get(AutoBinWork, host.work_id)
        args = dict(work_line_id=1, arrival_id=work.arrival_id)
        await host.work_plans.start_bin(session, **args, now_ms=20)
    await host.settle("outbound.bin.work_plan@v1", dict(result="WAIT", retry_after_ms=10, **extra))
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(session, **args, now_ms=30)
        await host.work_plans.start_bin(session, **args, now_ms=40)
    await host.settle("outbound.bin.work_plan@v1", ready_bin())
    async with host.factory.begin() as session:
        await host.work_plans.consume_bin(session, **args, now_ms=50)
        child = await session.scalar(select(AutoOutboundPlate))
        assert child
        await host.outbound.advance(session, work_line_id=1, plate_id=child.id, now_ms=60)
        assert child.pick_command_code


@pytest.mark.parametrize("direction_host", ["postgres"], indirect=True)
@pytest.mark.parametrize("held", ["nothing", "child", "grant"])
async def test_close_defers_on_contended_same_cell_prefetch(decided_outbound, held):
    from app.businesses.smt_auto.locking import WorkLineBusy
    from app.businesses.smt_auto.service import SmtAutoService

    host = decided_outbound
    await host.settle("outbound.bin.work_plan@v1", ready_bin("C1", 1))
    async with host.factory.begin() as s:
        await consume_bin_plan(host, s, now_ms=55)
        child = await s.scalar(
            select(AutoOutboundPlate).where(AutoOutboundPlate.id != host.plate_id)
        )
    await host.settle(
        "outbound.bin.material.decide@v1",
        dict(
            result="REJECT",
            source_disposition="CLOSE",
            business_exception_code="BARCODE_INVALID",
            ng_locator=dict(type="NG_ZONE", zone_code="MATERIAL_NG_01"),
        ),
    )
    service = SmtAutoService(host.dispatch.capabilities)
    service.outbound = host.outbound
    async with host.factory.begin() as other:
        if held == "child":
            await other.get(AutoOutboundPlate, child.id, with_for_update=True)
        if held == "grant":
            await other.get(AutoOutboundDecisionRound, child.grant_round_id, with_for_update=True)
        try:
            await asyncio.wait_for(
                service.advance("OUTBOUND_PLATE", host.plate_id, now_ms=60), timeout=1.5
            )
        except WorkLineBusy:
            assert held != "nothing"
        except TimeoutError:
            pytest.fail("CLOSE blocked >1.5s on " + held)
        else:
            assert held == "nothing"
    if held != "nothing":
        await service.advance("OUTBOUND_PLATE", host.plate_id, now_ms=100)
    async with host.factory.begin() as s:
        p = await s.get(AutoOutboundPlate, host.plate_id)
        c = await s.get(AutoOutboundPlate, child.id)
        assert p.put_command_code and c.business_status == "CANCELLED"
