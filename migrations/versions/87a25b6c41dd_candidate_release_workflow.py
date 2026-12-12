"""Record campaign completion candidates and candidate release decisions.

Revision ID: 87a25b6c41dd
Revises: 486df5c3db11
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "87a25b6c41dd"
down_revision: str | Sequence[str] | None = "486df5c3db11"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the selected completion candidate and audited admin event types."""

    op.add_column(
        "campaign",
        sa.Column("completion_candidate_report_id", sa.Uuid(), nullable=True),
    )
    op.create_foreign_key(
        "fk_campaign_completion_candidate_report_id",
        "campaign",
        "candidate_report",
        ["completion_candidate_report_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid",
        "administrative_event",
        "event_type IN ('executor_trusted', 'node_revoked', "
        "'campaign_completed', 'candidate_disclosed')",
    )


def downgrade() -> None:
    """Remove release events and the selected completion candidate."""

    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid",
        "administrative_event",
        "event_type IN ('executor_trusted', 'node_revoked')",
    )
    op.drop_constraint(
        "fk_campaign_completion_candidate_report_id", "campaign", type_="foreignkey"
    )
    op.drop_column("campaign", "completion_candidate_report_id")
