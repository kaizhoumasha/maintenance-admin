"""add sorting task force-close permission"""

import sqlalchemy as sa
from alembic import op

revision = "sorting_force_close_permission_v1"
down_revision = "opening_task_align_v1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    conn = op.get_bind()
    permission_id = conn.execute(
        sa.text("SELECT id FROM permission WHERE code = :code"),
        {"code": "sorting:task:force_close"},
    ).scalar()
    if permission_id is None:
        conn.execute(
            sa.text("INSERT INTO permission (code, name) VALUES (:code, :name)"),
            {"code": "sorting:task:force_close", "name": "强制关闭 SORTING 任务"},
        )
        permission_id = conn.execute(
            sa.text("SELECT id FROM permission WHERE code = :code"),
            {"code": "sorting:task:force_close"},
        ).scalar()
    conn.execute(
        sa.text(
            "INSERT INTO role_permission (role_id, permission_id) "
            "SELECT r.id, :permission_id FROM role r WHERE r.name = 'admin' "
            "AND NOT EXISTS (SELECT 1 FROM role_permission rp "
            "WHERE rp.role_id = r.id AND rp.permission_id = :permission_id)"
        ),
        {"permission_id": permission_id},
    )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "DELETE FROM role_permission WHERE permission_id IN "
            "(SELECT id FROM permission WHERE code = :code)"
        ),
        {"code": "sorting:task:force_close"},
    )
    conn.execute(
        sa.text("DELETE FROM permission WHERE code = :code"),
        {"code": "sorting:task:force_close"},
    )
