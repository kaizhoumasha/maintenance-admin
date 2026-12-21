"""Persist one-shot downstream BIN route intent."""

import sqlalchemy as sa
from alembic import op

revision = "bin_route_20261221"
down_revision = "exception_notify_action_20261217"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    schema = "enterprise_backend"
    op.add_column(
        "bin_roller_bin_passage",
        sa.Column("bin_route", sa.String(length=20), nullable=True),
        schema=schema,
    )
    op.add_column(
        "bin_roller_bin_passage",
        sa.Column("bin_route_consumed_at_ms", sa.BigInteger(), nullable=True),
        schema=schema,
    )
    op.create_check_constraint(
        "bin_roller_bin_passage_route",
        "bin_roller_bin_passage",
        "bin_route IS NULL OR bin_route IN ('NORMAL','NG')",
        schema=schema,
    )


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    schema = "enterprise_backend"
    op.drop_constraint(
        "bin_roller_bin_passage_route",
        "bin_roller_bin_passage",
        schema=schema,
        type_="check",
    )
    op.drop_column(
        "bin_roller_bin_passage",
        "bin_route_consumed_at_ms",
        schema=schema,
    )
    op.drop_column("bin_roller_bin_passage", "bin_route", schema=schema)
