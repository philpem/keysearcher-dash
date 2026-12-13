"""Add reusable test campaigns for worker qualification.

Revision ID: f43a9c712e80
Revises: b72b53d215f4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f43a9c712e80"
down_revision: str | Sequence[str] | None = "b72b53d215f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Mark selected test campaigns as reusable qualification sources."""

    op.add_column(
        "campaign",
        sa.Column(
            "qualification_pool",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.create_check_constraint(
        "campaign_qualification_pool_test_only",
        "campaign",
        "NOT qualification_pool OR kind = 'test'",
    )
    op.alter_column("campaign", "qualification_pool", server_default=None)


def downgrade() -> None:
    """Remove reusable qualification-pool metadata."""

    op.drop_constraint(
        "campaign_qualification_pool_test_only", "campaign", type_="check"
    )
    op.drop_column("campaign", "qualification_pool")
