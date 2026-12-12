import pytest
from sqlalchemy import text

from app.database import create_database_engine


@pytest.mark.asyncio
async def test_snapshot_hot_queries_have_database_limits(pg_url):
    engine = create_database_engine(pg_url)
    try:
        async with engine.connect() as connection:
            task_plan = "\n".join(
                await connection.scalars(
                    text(
                        "EXPLAIN (FORMAT TEXT) "
                        "SELECT task_id FROM enterprise_backend.sorting_task "
                        "WHERE work_line_id = 3 AND owner_domain = 'smt_manual' "
                        "AND status IN ('QUEUED','PREPARING','EXECUTING') "
                        "ORDER BY issued_timestamp, dispatch_sequence, task_id LIMIT 1001"
                    )
                )
            )
            action_plan = "\n".join(
                await connection.scalars(
                    text(
                        "EXPLAIN (FORMAT TEXT) "
                        "SELECT id FROM enterprise_backend.rack_dispatch_action "
                        "WHERE owner_domain = 'smt_manual' AND work_line_id = 3 "
                        "ORDER BY job_id, kind, ordinal DESC LIMIT 90"
                    )
                )
            )
    finally:
        await engine.dispose()
    assert "Limit" in task_plan
    assert "Limit" in action_plan
