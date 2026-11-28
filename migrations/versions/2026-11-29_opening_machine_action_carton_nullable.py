"""Allow carton identity to be filled after the SCAN1 callback."""

import sqlalchemy as sa
from alembic import op

revision = "opening_machine_action_carton_nullable_v1"
down_revision = "opening_machine_actions_v1"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "opening_machine_action", "carton_id", existing_type=sa.String(128), nullable=True
    )


def downgrade():
    op.alter_column(
        "opening_machine_action", "carton_id", existing_type=sa.String(128), nullable=False
    )
