"""Add explicit campaign publication state and audit events.

Revision ID: 51db8aa620e2
Revises: e63d4b7a129f
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "51db8aa620e2"
down_revision: str | None = "e63d4b7a129f"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'campaign_coverage_reconciled', "
    "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
    "'node_revoked', 'backend_results_rework_requested')"
)
_NEW_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'campaign_coverage_reconciled', "
    "'campaign_published', 'campaign_unpublished', "
    "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
    "'node_revoked', 'backend_results_rework_requested')"
)


def upgrade() -> None:
    """Keep existing campaigns private until an administrator publishes one."""

    op.add_column(
        "campaign",
        sa.Column(
            "publicly_visible",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.alter_column("campaign", "publicly_visible", server_default=None)
    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid", "administrative_event", _NEW_EVENTS
    )


def downgrade() -> None:
    """Remove publication events before restoring the narrower event domain."""

    op.execute(
        sa.text(
            "DELETE FROM administrative_event "
            "WHERE event_type IN ('campaign_published', 'campaign_unpublished')"
        )
    )
    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid", "administrative_event", _OLD_EVENTS
    )
    op.drop_column("campaign", "publicly_visible")
