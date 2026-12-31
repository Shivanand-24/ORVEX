"""Add is_platform_admin flag to users for platform-level RBAC

Revision ID: 0012_user_platform_admin
Revises: 0011_worker_heartbeats
Create Date: 2026-12-31 18:30:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0012_user_platform_admin"
down_revision: Union[str, None] = "0011_worker_heartbeats"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "is_platform_admin",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "is_platform_admin")
