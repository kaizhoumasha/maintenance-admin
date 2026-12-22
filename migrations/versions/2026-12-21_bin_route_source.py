"""Keep the SCAN3 NG route tied to its source passage."""

import sqlalchemy as sa
from alembic import op

revision = "bin_route_source_20261221"
down_revision = "bin_route_20261221"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.add_column(
        "bin_roller_bin_return",
        sa.Column("bin_route_passage_id", sa.String(length=36), nullable=True),
        schema="enterprise_backend",
    )


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.drop_column(
        "bin_roller_bin_return",
        "bin_route_passage_id",
        schema="enterprise_backend",
    )
