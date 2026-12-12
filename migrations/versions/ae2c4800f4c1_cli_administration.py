"""Expand audited CLI administration event types.

Revision ID: ae2c4800f4c1
Revises: 87a25b6c41dd
"""

from collections.abc import Sequence

from alembic import op

revision: str = "ae2c4800f4c1"
down_revision: str | Sequence[str] | None = "87a25b6c41dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Permit audited lifecycle and trust-revocation decisions."""

    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid",
        "administrative_event",
        "event_type IN ('campaign_created', 'campaign_activated', "
        "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
        "'campaign_completed', 'candidate_disclosed', 'executor_trusted', "
        "'executor_untrusted', 'node_revoked')",
    )


def downgrade() -> None:
    """Restore the old constraint only when no new audit evidence would be lost."""

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM administrative_event
                 WHERE event_type IN (
                     'campaign_created', 'campaign_activated', 'campaign_paused',
                     'campaign_resumed', 'campaign_cancelled', 'executor_untrusted'
                 )
            ) THEN
                RAISE EXCEPTION
                    'cannot downgrade without discarding administrative events';
            END IF;
        END
        $$
        """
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
