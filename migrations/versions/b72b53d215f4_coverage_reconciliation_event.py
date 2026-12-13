"""Permit audited repair of derived campaign coverage.

Revision ID: b72b53d215f4
Revises: ae2c4800f4c1
"""

from collections.abc import Sequence

from alembic import op

revision: str = "b72b53d215f4"
down_revision: str | Sequence[str] | None = "ae2c4800f4c1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Allow the coverage reconciliation audit event."""

    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid",
        "administrative_event",
        "event_type IN ('campaign_created', 'campaign_activated', "
        "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
        "'campaign_completed', 'campaign_coverage_reconciled', "
        "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
        "'node_revoked')",
    )


def downgrade() -> None:
    """Remove the event type only when no reconciliation evidence exists."""

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM administrative_event
                 WHERE event_type = 'campaign_coverage_reconciled'
            ) THEN
                RAISE EXCEPTION
                    'cannot downgrade with coverage reconciliation events';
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
        "event_type IN ('campaign_created', 'campaign_activated', "
        "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
        "'campaign_completed', 'candidate_disclosed', 'executor_trusted', "
        "'executor_untrusted', 'node_revoked')",
    )
