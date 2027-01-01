#!/usr/bin/env python3
"""Read-only workline inventory. Cut over to an empty database and retain the old one."""

from __future__ import annotations

import argparse
import asyncio
import os

import asyncpg


async def clear(database_url: str, workline_code: str, *, dry_run: bool) -> dict[str, int]:
    if not dry_run:
        raise RuntimeError("workline history is read-only; cut over to a new empty database")
    workline_code = workline_code.strip()
    if not workline_code:
        raise ValueError("workline code must be non-empty")
    url = database_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    conn = await asyncpg.connect(url)
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            line_id = await conn.fetchval(
                "SELECT id FROM enterprise_backend.work_lines WHERE line_code = $1",
                workline_code,
            )
            if line_id is None:
                raise ValueError(f"workline not found: {workline_code}")
            # A reused line code is not ownership. Count only original command references.
            counts = await conn.fetchrow(
                """
                WITH tasks AS (
                    SELECT task_id, task_type, status, pending
                    FROM enterprise_backend.sorting_task
                    WHERE work_line_id = $1 AND workline_code = $2
                ), bins AS (
                    SELECT b.* FROM enterprise_backend.sorting_bins b
                    WHERE b.work_line_id = $1 AND (b.task_id IS NULL OR b.task_id IN (
                        SELECT task_id FROM tasks WHERE task_type = 'AUTO'
                    ))
                ), commands AS (
                    SELECT 'smt_auto' AS owner_domain, scan2_release_command_code AS command_code
                    FROM bins
                    UNION
                    SELECT 'smt_auto', unnest(ARRAY[pick_command_code, put_command_code])
                    FROM enterprise_backend.sorting_materials
                    WHERE work_line_id = $1 AND task_id IN (
                        SELECT task_id FROM tasks WHERE task_type = 'AUTO'
                    )
                    UNION
                    SELECT 'smt_manual', command_code FROM enterprise_backend.sorting_bins
                    WHERE work_line_id = $1 AND task_id IN (
                        SELECT task_id FROM tasks WHERE task_type = 'MANUAL'
                    ) AND command_code IS NOT NULL
                )
                SELECT count(*) AS sorting_tasks,
                    count(*) FILTER (WHERE pending) AS pending_tasks,
                    count(*) FILTER (WHERE status NOT IN ('CANCELLED','COMPLETED'))
                        AS nonterminal_tasks,
                    (SELECT count(*) FROM enterprise_backend.sorting_task
                     WHERE (work_line_id = $1) <> (workline_code = $2)) AS stale_tasks,
                    (SELECT count(*) FROM bins WHERE task_id IS NULL) AS unowned_bins,
                    (SELECT count(*) FROM bins WHERE pending) AS pending_bins,
                    (SELECT count(*) FROM enterprise_backend.transport_task
                     WHERE workline_id = ($1::integer)::text) AS transport_tasks,
                    (SELECT count(*) FROM enterprise_backend.ecs_command
                     JOIN commands USING (owner_domain, command_code)) AS ecs_commands
                FROM tasks
                """,
                line_id,
                workline_code,
            )
            return dict(counts)
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workline-code", required=True)
    parser.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    parser.add_argument("--dry-run", action="store_true", required=True)
    args = parser.parse_args()
    if not args.database_url:
        parser.error("--database-url or DATABASE_URL is required")
    print(asyncio.run(clear(args.database_url, args.workline_code, dry_run=args.dry_run)))


if __name__ == "__main__":
    main()
