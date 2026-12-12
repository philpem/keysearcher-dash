"""Add versioned candidate-balanced traversal configuration.

Revision ID: 1ea7ef47a865
Revises: e24300d78bf7
Create Date: 2026-12-12 17:22:40.152371
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "1ea7ef47a865"
down_revision: str | None = "e24300d78bf7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add immutable schedule version and shard-size policy to campaigns."""

    op.add_column(
        "campaign",
        sa.Column(
            "schedule_version",
            sa.Integer(),
            server_default="1",
            nullable=False,
        ),
    )
    op.add_column(
        "campaign",
        sa.Column(
            "shard_candidate_target",
            sa.BigInteger(),
            server_default="100000000000",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "campaign_shard_target_positive",
        "campaign",
        "shard_candidate_target > 0",
    )
    op.alter_column("campaign", "schedule_version", server_default=None)
    op.alter_column("campaign", "shard_candidate_target", server_default=None)


def downgrade() -> None:
    """Remove traversal compiler configuration."""

    op.drop_constraint("campaign_shard_target_positive", "campaign", type_="check")
    op.drop_column("campaign", "shard_candidate_target")
    op.drop_column("campaign", "schedule_version")
