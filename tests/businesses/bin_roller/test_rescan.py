"""New point attempts retain the original round and physical order."""


async def test_failed_rescan_keeps_first_fifo_order(roller_scans):
    flow = roller_scans
    await flow.scan("SCAN3", "A000000001-B", timestamp=10)
    original_scan = await flow.scan("SCAN4", "A000000001-B", timestamp=11)
    async with flow.factory() as session:
        first = (await flow.rows(session, "return_round"))[0]
        arrival = next(a for a in await flow.rows(session, "scan_arrival") if a["point"] == "SCAN4")
    await flow.result(arrival["command_code"], "SCAN4", status="FAILED")
    await flow.scan("SCAN3", "A000000002-B", timestamp=20)
    await flow.scan("SCAN4", "A000000002-B", timestamp=21)
    retry_scan = await flow.scan("SCAN4", "A000000001-B", timestamp=30)
    async with flow.factory() as session:
        attempts = [a for a in await flow.rows(session, "scan_arrival") if a["point"] == "SCAN4"]
    for a in attempts:
        await flow.result(a["command_code"], "SCAN4")
    async with flow.factory.begin() as session:
        from app.businesses._components.bin_roller.ports import RollerWorkRef

        for row in await flow.rows(session, "bin_return"):
            await flow.roller.advance(session, RollerWorkRef("RETURN", row["id"]))
        candidates = await flow.roller.get_return_candidates(session, work_line_id=1)
        assert [r["bin_code"] for r in candidates] == ["A000000001", "A000000002"]
        current = next(
            r for r in await flow.rows(session, "return_round") if r["id"] == first["id"]
        )
        assert current["first_scan4_event_id"] == first["first_scan4_event_id"]
        assert (await flow.command(session, arrival["command_code"])).source_event_receipt_id == (
            original_scan.receipt_id
        )
        current_command = await flow.command(session, current["scan4_command_code"])
        assert current_command.source_event_receipt_id == retry_scan.receipt_id
