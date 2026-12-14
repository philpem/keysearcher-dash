"""Persist the highest aggregate leased-executor search rate.

Revision ID: c0a8b9d2e4f1
Revises: 4ab9c5de1287
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c0a8b9d2e4f1"
down_revision: str | Sequence[str] | None = "4ab9c5de1287"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add an exact peak for activity observed after this migration."""

    op.add_column(
        "campaign",
        sa.Column(
            "peak_search_rate",
            sa.BigInteger(),
            nullable=False,
            server_default="0",
        ),
    )
    op.alter_column("campaign", "peak_search_rate", server_default=None)
    op.create_check_constraint(
        "campaign_peak_search_rate_nonnegative",
        "campaign",
        "peak_search_rate >= 0",
    )


def downgrade() -> None:
    """Remove the derived public aggregate."""

    op.drop_constraint(
        "campaign_peak_search_rate_nonnegative",
        "campaign",
        type_="check",
    )
    op.drop_column("campaign", "peak_search_rate")
