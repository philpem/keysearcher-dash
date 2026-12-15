"""Permit audited changes to public contributor names.

Revision ID: 6d91bca47e20
Revises: 51db8aa620e2
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6d91bca47e20"
down_revision: str | None = "51db8aa620e2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'campaign_coverage_reconciled', "
    "'campaign_published', 'campaign_unpublished', "
    "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
    "'node_revoked', 'backend_results_rework_requested')"
)
_NEW_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'campaign_coverage_reconciled', "
    "'campaign_published', 'campaign_unpublished', "
    "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
    "'node_revoked', 'node_public_name_changed', "
    "'backend_results_rework_requested')"
)


def upgrade() -> None:
    """Extend the administrative event domain for contributor names."""

    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid", "administrative_event", _NEW_EVENTS
    )


def downgrade() -> None:
    """Restore the old domain only when no name audit evidence would be lost."""

    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM administrative_event
                     WHERE event_type = 'node_public_name_changed'
                ) THEN
                    RAISE EXCEPTION
                        'cannot downgrade without discarding public-name events';
                END IF;
            END
            $$
            """
        )
    )
    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid", "administrative_event", _OLD_EVENTS
    )
