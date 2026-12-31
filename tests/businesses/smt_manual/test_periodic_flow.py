"""Scheduling follows original work and new facts, across all manual lines."""

from dataclasses import replace

import pytest

from app.businesses.smt_manual.service import SmtManualService


@pytest.mark.parametrize("manual_sessions", ["sqlite", "postgres"], indirect=True)
async def test_prepare_and_plan_wait_can_sleep_but_not_a_second_ready_line(manual_host):
    flow = manual_host
    check = flow.host.periodic_terminal
    assert await check()
    await flow.issue()
    assert not await check()
    await flow.prepare()
    assert await check()
    await flow.accept_prepare()
    assert await check()
    timed = SmtManualService(flow.host.capabilities, first_plan_wait_ms=5000)
    assert not await timed.periodic_terminal()
    await flow.issue("second", line=2)
    assert not await check()
    await flow.prepare(line=2)
    assert await check()


async def test_entry_report_and_direct_work_resume_from_original_facts(manual_host, monkeypatch):
    flow = manual_host
    check = flow.host.periodic_terminal
    await flow.ready()
    await flow.plan()
    await flow.reconcile()
    await flow.rack_advance()
    entry = (await flow.rows("rack_action"))[0]
    await flow.acknowledge(entry)
    assert await check()
    assert (await flow.rack_outcome(face="A")).status_code == 202
    assert not await check()
    assert await flow.rack_advance() == "WORKING"
    assert await check()
    await flow.rack_response("rack_report", {}, code="RECORDED")
    assert not await check()
    await flow.consume_report()
    assert await check()
    assert (await flow.deliver(flow.notification())).status_code == 202
    assert not await check()
    assert await flow.rack_advance() == "WAITING_FOR_DEPARTURE"
    # Completion confirmation is independently runnable while departure is outstanding.
    assert not await check()
    await flow.host.advance("TASK", "T1")
    assert await check()
    # Even while departure is waiting, a revised entry observation must be consumed.
    transport = flow.host.capabilities.transport
    read = transport.get_result

    async def revised(session, **kwargs):
        original = await read(session, **kwargs)
        return replace(original, has_pending_outcome=True, pending_revision=2)

    with monkeypatch.context() as patch:
        patch.setattr(transport, "get_result", revised)
        assert not await check()
    await flow.rack_response("rack_departure", dict(result="WAIT", retry_after_ms=5000))
    assert not await check()
    await flow.rack_advance()
    assert not await check()


async def test_admission_wait_keeps_deadline_and_fresh_result_wakes(manual_host):
    flow = manual_host
    await flow.ready()
    await flow.scan()
    work = (await flow.rows("manual_bin"))[0]
    assert await flow.host.periodic_terminal()
    await flow.decision(dict(result="WAIT", retry_after_ms=5000))
    assert not await flow.host.periodic_terminal()
    assert await flow.advance("bin", work["arrival_id"]) == "WAIT"
    assert not await flow.host.periodic_terminal()
    assert len(await flow.rows("admission")) == 1


async def test_human_wait_release_and_completion_are_independent(
    manual_host, manual_completion_tools
):
    flow = manual_host
    check = flow.host.periodic_terminal
    await flow.ready()
    await flow.bin_plan(cancel=True)
    await flow.scan()
    arrival = (await flow.rows("manual_bin"))[0]["arrival_id"]
    await flow.decision(dict(result="WORK_REQUIRED", task_id="T1", requirements={}))
    await flow.advance("bin", arrival)
    assert (await flow.rows("manual_bin"))[0]["state"] == "WORK_REQUIRED"
    await flow.host.scan_pending()
    assert await check()
    await flow.deliver(flow.completion())
    assert not await check()
    await flow.host.advance("MANUAL_COMPLETION", (await flow.rows("completion"))[0]["operation_id"])
    assert not await check()
    await flow.confirm()
    assert await check()
    await flow.result((await flow.rows("manual_bin"))[0]["command_code"])
    assert not await check()
    await flow.host.advance("SCAN2_RELEASE", arrival)
    assert await check()
    await flow.confirmation_response(dict(result="BUSINESS_IN_PROGRESS", retry_after_ms=5000))
    assert not await check()
    await flow.confirm()
    assert not await check()


async def test_supply_wait_checks_transport_before_and_after_missed_callback(
    manual_host, manual_supply
):
    flow = manual_host
    await flow.ready()
    await flow.bin_plan()
    assert not await flow.host.periodic_terminal()
    await flow.start_supply()
    (entry,) = await flow.rows("rack_action", component=True)
    await flow.acknowledge(entry)
    assert await flow.host.periodic_terminal()
    await flow.rack_outcome(entry, face=entry["target_face"])
    assert not await flow.host.periodic_terminal()
    await flow.host.advance("RACK_CYCLE", entry["cycle_id"])
    assert await flow.host.periodic_terminal()
    await flow.withdraw_supply()
    assert not await flow.host.periodic_terminal()


async def test_return_results_wake_drain_and_wait_keeps_retry(formal_manual, monkeypatch):
    from app import business_wakeups

    flow = formal_manual
    monkeypatch.setattr(business_wakeups, "enqueue_business", flow.notices.append)
    await flow.scan("SCAN3", "A000000001-B", timestamp=10)
    await flow.scan("SCAN4", "A000000001-B", timestamp=11)
    await flow.dispatch()
    check = flow.host.periodic_terminal
    assert await check()
    for row in await flow.rows("scan_arrival", roller=True):
        await flow.result(row["command_code"])
        assert not await check()
        await flow.host.advance("RETURN", row["id"])
    await flow.host.scan_pending()
    assert len(await flow.rows("drain", roller=True)) == 1
    assert await check()
    await flow.dispatch()
    assert not await check()
    await flow.host.scan_pending()
    assert not await check()


async def test_queued_successor_and_timed_start(manual_host):
    flow = manual_host
    await flow.ready()
    await flow.issue("next")
    assert await flow.host.periodic_terminal()
    await flow.issue("later", line=2, not_before=9999999999999)
    assert not await flow.host.periodic_terminal()


async def test_result_wait_does_not_hide_new_plan_or_other_work(manual_host):
    flow = manual_host
    await flow.ready()
    await flow.plan()
    await flow.reconcile()
    await flow.rack_advance()
    assert await flow.host.periodic_terminal()
    assert (await flow.issue("other", line=2)).status_code == 202
    assert not await flow.host.periodic_terminal()


async def test_expired_entry_retains_responsibility_and_rechecks_original_result(manual_host):
    from app.models import ReliableMessage

    flow = manual_host
    await flow.ready()
    await flow.plan()
    await flow.reconcile()
    await flow.rack_advance()
    (action,) = await flow.rows("rack_action")
    async with flow.factory.begin() as session:
        message = await session.get(ReliableMessage, action["submit_message_id"])
        message.status, message.delivery_uncertain = "EXPIRED", True
    assert await flow.host.periodic_terminal()
    assert await flow.rows("rack_action") == [action]
    assert (await flow.rack_outcome(face="A")).status_code == 202
    assert not await flow.host.periodic_terminal()
    await flow.host.scan_pending()
    async with flow.factory() as session:
        assert (await session.get(ReliableMessage, action["submit_message_id"])).status == "EXPIRED"
    assert len(await flow.rows("rack_action")) == 1


async def test_drain_sleeps_only_while_current_rack_or_move_waits(callback_db, monkeypatch):
    from tests.helpers import formal_manual_fixture

    async with formal_manual_fixture(callback_db, monkeypatch) as flow:
        await _drain_cycle(flow, monkeypatch)


async def _drain_cycle(flow, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import select

    from app import business_wakeups
    from app.models import ReliableDeliveryAttempt
    from app.tasks.callback_tasks import run_history_cleanup
    from tests.helpers import manual_return_opportunity

    monkeypatch.setattr(business_wakeups, "enqueue_business", flow.notices.append)
    await flow.scan("SCAN3", "A000000001-B", timestamp=10)
    await flow.scan("SCAN4", "A000000001-B", timestamp=11)
    await flow.dispatch()
    for row in await flow.rows("scan_arrival", roller=True):
        await flow.result(row["command_code"])
        await flow.host.advance("RETURN", row["id"])
    face = await manual_return_opportunity(flow)
    check = flow.host.periodic_terminal
    assert await check()
    flow.return_decision = dict(
        result="READY",
        moves=[
            dict(
                sequence_no=1,
                bin_code="A000000001",
                target=dict(
                    type="RACK_BIN_SLOT",
                    rack_id=flow.prefix + "-return-0",
                    rack_face="A",
                    slot_id="S1",
                ),
            )
        ],
    )
    await flow.dispatch()
    assert not await check()
    await flow.host.advance("FACE", face)
    move = (await flow.rows("return_batch", roller=True))[0]["transport_task_id"]
    assert move
    await flow.dispatch()
    assert await check()
    original_keys = {
        move,
        *(item["command_code"] for item in await flow.rows("scan_arrival", roller=True)),
    }

    async def retained():
        async with flow.factory() as session:
            return set(await session.scalars(select(ReliableDeliveryAttempt.business_key)))

    assert original_keys <= await retained()
    await run_history_cleanup(flow.factory, now=datetime.now(UTC) + timedelta(days=91))
    assert original_keys <= await retained()


async def test_supply_move_sleeps_until_new_result(manual_host, manual_supply):
    flow = manual_host
    await flow.ready()
    await flow.bin_plan()
    face = await flow.start_supply(feed=True)
    assert await flow.host.periodic_terminal()
    segment = await flow.start_feed_move(face)
    assert await flow.host.periodic_terminal()
    await flow.feed_result(segment)
    assert not await flow.host.periodic_terminal()


async def test_unknown_entry_waits_only_after_original_outcome_was_consumed(manual_host):
    flow = manual_host
    await flow.ready()
    await flow.plan()
    await flow.reconcile()
    await flow.rack_outcome(status="FAILED", unknown=True)
    assert not await flow.host.periodic_terminal()
    assert await flow.rack_advance() == "POSITION_UNKNOWN"
    assert await flow.host.periodic_terminal()
    await flow.rack_outcome(revision=2, face="A")
    assert not await flow.host.periodic_terminal()
    assert await flow.rack_advance() == "WORKING"


async def test_departure_ack_is_runnable_without_final_motion_result(manual_host):
    flow = manual_host
    await flow.ready()
    await flow.plan()
    await flow.reconcile()
    await flow.rack_outcome(face="A")
    await flow.rack_advance()
    await flow.deliver(flow.notification())
    await flow.rack_advance()
    await flow.rack_response(
        "rack_departure",
        dict(result="READY", rack_destination=dict(type="ZONE", location_code="STORE")),
    )
    await flow.rack_advance()
    depart = next(a for a in await flow.rows("rack_action") if a["kind"] == "DEPART")
    assert await flow.host.periodic_terminal()
    await flow.acknowledge(depart)
    assert not await flow.host.periodic_terminal()
    assert await flow.rack_advance() == "COMPLETED"


async def test_transfer_wait_tracks_remaining_direct_demand(manual_host):
    flow = manual_host
    await flow.ready()
    await flow.plan(target=dict(rack_id="TARGET", rack_face="B"))
    await flow.host.advance("TASK", "T1")
    transfer = next(r for r in await flow.rows("rack") if r["role"] == "TRANSFER")
    entry = next(a for a in await flow.rows("rack_action") if a["rack_work_id"] == transfer["id"])
    await flow.rack_outcome(entry, face="B")
    await flow.host.advance("MANUAL_RACK", transfer["id"])
    assert await flow.host.periodic_terminal()
    await flow.deliver(flow.notification())
    assert not await flow.host.periodic_terminal()
    assert await flow.host.advance("MANUAL_RACK", transfer["id"]) == "WAITING_FOR_DEPARTURE"


async def test_worker_pauses_and_recheck_rediscovers_committed_prepare(formal_manual, monkeypatch):
    from app import business_wakeups
    from app.tasks.business_tasks import advance_pending

    flow = formal_manual
    monkeypatch.setattr(business_wakeups, "enqueue_business", flow.notices.append)
    task = flow.prefix + "-recheck"
    assert (await flow.issue(task)).status_code == 202
    first = await advance_pending(flow.factory, "smt_manual", evaluate_terminal=True)
    assert first.terminal
    flow.notices.clear()
    await flow.dispatch()
    assert "smt_manual" in flow.notices
    # Drop the immediate notification. The shared read must find the original reply.
    flow.notices.clear()
    assert not await flow.runtime.periodic_terminals["smt_manual"]()
    assert not (await flow.rows("task"))[0]["prepare_accepted"]
    second = await advance_pending(flow.factory, "smt_manual", evaluate_terminal=True)
    assert second.terminal
    assert (await flow.rows("task"))[0]["prepare_accepted"]
    assert (
        len(
            [
                body
                for _, body in flow.requests
                if body.get("operation") == "sorting.task.prepare@v1"
            ]
        )
        == 1
    )
