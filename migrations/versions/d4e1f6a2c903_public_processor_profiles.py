"""Add public processor metadata and self-service node profiles.

Revision ID: d4e1f6a2c903
Revises: 6d91bca47e20
Create Date: 2026-12-15
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4e1f6a2c903"
down_revision: str | None = "6d91bca47e20"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_OLD_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'campaign_coverage_reconciled', "
    "'campaign_published', 'campaign_unpublished', "
    "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
    "'node_revoked', 'node_public_name_changed', "
    "'backend_results_rework_requested')"
)
_NEW_EVENTS = (
    _OLD_EVENTS[:-1]
    + ", 'node_public_profile_changed', 'node_public_profile_moderated')"
)


def upgrade() -> None:
    """Store bounded public metadata and one-time profile claims."""

    op.add_column("node", sa.Column("public_description", sa.String(240)))
    op.add_column("node", sa.Column("administrator_name_override", sa.String(80)))
    op.add_column("node", sa.Column("profile_claim_digest", sa.LargeBinary(32)))
    op.add_column(
        "node", sa.Column("profile_claim_expires_at", sa.DateTime(timezone=True))
    )
    op.add_column("executor", sa.Column("hardware_model", sa.String(80)))
    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid", "administrative_event", _NEW_EVENTS
    )


def downgrade() -> None:
    """Remove profile metadata only if no profile audit evidence exists."""

    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (
                    SELECT 1 FROM administrative_event
                     WHERE event_type IN (
                         'node_public_profile_changed',
                         'node_public_profile_moderated'
                     )
                ) THEN
                    RAISE EXCEPTION
                        'cannot downgrade without discarding public-profile events';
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
    op.drop_column("executor", "hardware_model")
    op.drop_column("node", "profile_claim_expires_at")
    op.drop_column("node", "profile_claim_digest")
    op.drop_column("node", "administrator_name_override")
    op.drop_column("node", "public_description")
