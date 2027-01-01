"""Build the sorting-task execution schema on an unused sorting database."""

from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "sorting_materials_20261231"
down_revision = "om_wait_reason_20261227"
branch_labels = None
depends_on = None

_OLD = (
    "smt_auto_inbound_plate",
    "smt_auto_outbound_plate",
    "smt_auto_inbound_decision_round",
    "smt_auto_outbound_decision_round",
    "smt_auto_bin_work",
    "smt_auto_inbound_source_member",
    "smt_auto_outbound_source_member",
    "smt_auto_supply_member",
    "smt_auto_task_request",
    "smt_auto_task_input",
)


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        # SQLite baseline uses current metadata. Never silently stamp a legacy database.
        if not sa.inspect(bind).has_table("sorting_materials"):
            raise RuntimeError("rebuild the SQLite test database from an empty baseline")
        return
    tables = ", ".join(_OLD)
    bind.exec_driver_sql("LOCK TABLE sorting_task, " + tables + " IN ACCESS EXCLUSIVE MODE NOWAIT")
    for table in ("sorting_task", *_OLD):
        if bind.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first():
            raise RuntimeError("sorting rewrite requires an empty database, no data is imported")
    # Drop the legacy AUTO detail cycle together, without CASCADE.  The shared
    # sorting_task identity also serves MANUAL, whose detail tables remain owned
    # by the MANUAL runtime until that storage migration is completed.
    bind.exec_driver_sql("DROP TABLE " + tables)
    ddl = Path(__file__).parents[1].joinpath("sorting_materials_v1.sql").read_text()
    for statement in ddl.split(";"):
        if statement.strip():
            bind.exec_driver_sql(statement.strip())


def downgrade():
    raise RuntimeError("restore the previous database and application together")
