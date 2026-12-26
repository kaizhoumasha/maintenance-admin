"""Remove the retired ARM03 quota action from opening-machine actions."""

from alembic import op

revision = "om_remove_quota_20261222"
down_revision = "bin_route_source_20261221"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    op.execute(
        "ALTER TABLE opening_machine_action "
        "DROP CONSTRAINT IF EXISTS opening_machine_action_opening_machine_action_kind_check_check"
    )
    op.execute(
        "ALTER TABLE opening_machine_action ADD CONSTRAINT "
        "opening_machine_action_opening_machine_action_kind_check_check "
        "CHECK (kind IN ('PICK_AND_PUT', 'OPEN_CARTON', 'PICK_LAYER_QUOTA', 'EXCEPTION_NOTIFY'))"
    )


def downgrade():
    raise RuntimeError("retired ARM03 quota actions are not restored")
