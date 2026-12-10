#!/usr/bin/env python3
"""Remove execution history for one work line from the integration database."""

from __future__ import annotations

import argparse
import asyncio
import os

import asyncpg

TABLES = (
    "smt_auto_task_request",
    "smt_auto_task_input",
    "smt_auto_supply_member",
    "smt_auto_inbound_source_member",
    "smt_auto_outbound_source_member",
    "smt_auto_bin_work",
    "smt_auto_inbound_plate",
    "smt_auto_inbound_decision_round",
    "smt_auto_outbound_plate",
    "smt_auto_outbound_decision_round",
)


async def clear(database_url: str, workline_code: str, *, dry_run: bool) -> None:
    workline_code = workline_code.strip()
    if not workline_code or "%" in workline_code or "_" in workline_code:
        raise ValueError("workline code must be non-empty and contain no SQL wildcard characters")
    conn = await asyncpg.connect(database_url)
    try:
        workline = await conn.fetchrow(
            "SELECT id FROM enterprise_backend.work_lines WHERE line_code = $1",
            workline_code,
        )
        if workline is None:
            raise ValueError(f"workline not found: {workline_code}")
        counts = await conn.fetch(
            """
            SELECT
              (SELECT count(*) FROM enterprise_backend.sorting_task
               WHERE workline_code = $1) AS sorting_tasks,
              (SELECT count(*) FROM enterprise_backend.transport_task
               WHERE workline_id = (SELECT id::text FROM enterprise_backend.work_lines
                                    WHERE line_code = $1)) AS transport_tasks,
              (SELECT count(*) FROM enterprise_backend.ecs_command
               WHERE target ILIKE '%' || $1 || '%' OR device_code ILIKE '%' || $1 || '%'
                  OR call_key ILIKE '%' || $1 || '%' OR input_raw::text ILIKE '%' || $1 || '%')
               AS ecs_commands
            """,
            workline_code,
        )
        async with conn.transaction():
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext($1))",
                workline_code,
            )
            await conn.execute(
                "CREATE TEMP TABLE _workline_ecs_codes (command_code text PRIMARY KEY)"
            )
            await conn.execute(
                """
                INSERT INTO _workline_ecs_codes(command_code)
                SELECT command_code FROM enterprise_backend.smt_manual_bin
                WHERE task_id IN (
                    SELECT task_id FROM enterprise_backend.sorting_task WHERE workline_code = $1
                )
                  AND command_code IS NOT NULL
                ON CONFLICT DO NOTHING
                """,
                workline_code,
            )
            unsafe = await conn.fetchval(
                """
                SELECT count(*) FROM enterprise_backend.sorting_task
                WHERE workline_code = $1
                  AND status NOT IN ('CLOSED', 'CANCELLED', 'COMPLETED', 'DONE')
                """,
                workline_code,
            )
            if unsafe:
                raise RuntimeError(f"{unsafe} non-terminal sorting tasks remain")
            if dry_run:
                print(dict(counts))
                return
            await conn.execute(
                """
                INSERT INTO _workline_ecs_codes(command_code)
                SELECT pick_command_code
                FROM enterprise_backend.smt_auto_inbound_plate
                WHERE task_id IN (
                    SELECT auto_task_id FROM enterprise_backend.sorting_task
                    WHERE workline_code = $1
                ) AND pick_command_code IS NOT NULL
                UNION
                SELECT put_command_code
                FROM enterprise_backend.smt_auto_inbound_plate
                WHERE task_id IN (
                    SELECT auto_task_id FROM enterprise_backend.sorting_task
                    WHERE workline_code = $1
                ) AND put_command_code IS NOT NULL
                UNION
                SELECT pick_command_code
                FROM enterprise_backend.smt_auto_outbound_plate
                WHERE task_id IN (
                    SELECT auto_task_id FROM enterprise_backend.sorting_task
                    WHERE workline_code = $1
                ) AND pick_command_code IS NOT NULL
                UNION
                SELECT put_command_code
                FROM enterprise_backend.smt_auto_outbound_plate
                WHERE task_id IN (
                    SELECT auto_task_id FROM enterprise_backend.sorting_task
                    WHERE workline_code = $1
                ) AND put_command_code IS NOT NULL
                UNION
                SELECT release_command_code
                FROM enterprise_backend.smt_auto_bin_work
                WHERE task_id IN (
                    SELECT auto_task_id FROM enterprise_backend.sorting_task
                    WHERE workline_code = $1
                ) AND release_command_code IS NOT NULL
                ON CONFLICT DO NOTHING
                """,
                workline_code,
            )
            for table in TABLES:
                await conn.execute(
                    f"DELETE FROM enterprise_backend.{table} "
                    "WHERE task_id IN (SELECT auto_task_id FROM enterprise_backend.sorting_task "
                    "WHERE workline_code = $1)",
                    workline_code,
                )
            await conn.execute(
                "DELETE FROM enterprise_backend.sorting_task WHERE workline_code = $1",
                workline_code,
            )
            await conn.execute(
                "DELETE FROM enterprise_backend.transport_task WHERE workline_id = "
                "(SELECT id::text FROM enterprise_backend.work_lines WHERE line_code = $1)",
                workline_code,
            )
            for table in (
                "bin_roller_bin_return",
                "bin_roller_bin_passage",
                "bin_roller_face_work",
                "bin_roller_workline_state",
                "rack_dispatch_action",
                "rack_dispatch_job",
                "smt_manual_bin",
                "smt_manual_input",
                "smt_manual_request",
                "opening_machine_task",
            ):
                column = (
                    "workline_code"
                    if table in {"rack_dispatch_job", "opening_machine_task"}
                    else "work_line_id"
                )
                predicate = (
                    "$1"
                    if column == "workline_code"
                    else "(SELECT id FROM enterprise_backend.work_lines WHERE line_code = $1)"
                )
                await conn.execute(
                    f"DELETE FROM enterprise_backend.{table} WHERE {column} = {predicate}",
                    workline_code,
                )
            await conn.execute(
                "DELETE FROM enterprise_backend.ecs_result_evidence WHERE command_code IN "
                "(SELECT command_code FROM _workline_ecs_codes)"
            )
            await conn.execute(
                "DELETE FROM enterprise_backend.ecs_send_evidence WHERE command_code IN "
                "(SELECT command_code FROM _workline_ecs_codes)"
            )
            await conn.execute(
                "DELETE FROM enterprise_backend.ecs_http_exchange WHERE command_code IN "
                "(SELECT command_code FROM _workline_ecs_codes)"
            )
            await conn.execute(
                "DELETE FROM enterprise_backend.ecs_command WHERE command_code IN "
                "(SELECT command_code FROM _workline_ecs_codes)"
            )
            remaining = await conn.fetchval(
                "SELECT count(*) FROM enterprise_backend.sorting_task WHERE workline_code = $1",
                workline_code,
            )
            if remaining:
                raise RuntimeError(f"cleanup incomplete: {remaining} sorting tasks remain")
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--workline-code", required=True)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"), required=False)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true")
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or DATABASE_URL is required")
    if not args.dry_run and not args.yes:
        parser.error("pass --yes to execute deletion, or use --dry-run")
    asyncio.run(clear(args.database_url, args.workline_code, dry_run=args.dry_run))


if __name__ == "__main__":
    main()
