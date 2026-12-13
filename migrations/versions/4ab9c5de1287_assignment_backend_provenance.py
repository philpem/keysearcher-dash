"""Snapshot backend provenance on assignments.

Revision ID: 4ab9c5de1287
Revises: 73fbc8a52b19
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4ab9c5de1287"
down_revision: str | Sequence[str] | None = "73fbc8a52b19"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_OLD_VALIDATION_EVENTS = (
    "event_type IN ('contributor_accepted', 'audit_requested', "
    "'qualification_match', 'qualification_mismatch', 'audit_match', "
    "'audit_mismatch', 'trusted_accepted', 'trusted_confirmation', "
    "'result_quarantined', 'trusted_resolution', 'trusted_conflict', "
    "'disputed_evidence', 'reputation_confirmed', 'reputation_reset')"
)
_NEW_VALIDATION_EVENTS = (
    "event_type IN ('contributor_accepted', 'audit_requested', "
    "'qualification_match', 'qualification_mismatch', 'audit_match', "
    "'audit_mismatch', 'trusted_accepted', 'trusted_confirmation', "
    "'result_quarantined', 'trusted_resolution', 'trusted_conflict', "
    "'disputed_evidence', 'reputation_confirmed', 'reputation_reset', "
    "'administrative_rework')"
)

_OLD_ADMINISTRATIVE_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'candidate_disclosed', 'executor_trusted', "
    "'executor_untrusted', 'node_revoked', 'campaign_coverage_reconciled')"
)
_NEW_ADMINISTRATIVE_EVENTS = (
    "event_type IN ('campaign_created', 'campaign_activated', "
    "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
    "'campaign_completed', 'candidate_disclosed', 'executor_trusted', "
    "'executor_untrusted', 'node_revoked', 'campaign_coverage_reconciled', "
    "'backend_results_rework_requested')"
)


def upgrade() -> None:
    """Retain the exact executor configuration which produced each lease."""

    op.add_column(
        "assignment", sa.Column("backend_version", sa.String(64), nullable=True)
    )
    op.add_column(
        "assignment",
        sa.Column("configuration_fingerprint", sa.String(128), nullable=True),
    )
    op.add_column(
        "assignment", sa.Column("configuration_generation", sa.Integer(), nullable=True)
    )
    # Historical leases predate snapshots. The current executor record is the
    # best available reconstruction; operators can distinguish that limitation
    # by deployment date when investigating old work.
    op.execute(
        "UPDATE assignment SET backend_version = executor.backend_version, "
        "configuration_fingerprint = executor.configuration_fingerprint, "
        "configuration_generation = executor.configuration_generation "
        "FROM executor WHERE assignment.executor_id = executor.id"
    )
    op.alter_column("assignment", "backend_version", nullable=False)
    op.alter_column("assignment", "configuration_fingerprint", nullable=False)
    op.alter_column("assignment", "configuration_generation", nullable=False)
    op.create_check_constraint(
        "assignment_configuration_generation_nonnegative",
        "assignment",
        "configuration_generation >= 0",
    )
    op.create_index(
        "ix_assignment_backend_configuration",
        "assignment",
        ["backend_kind", "backend_version", "configuration_fingerprint"],
    )

    op.drop_constraint("validation_event_type_valid", "validation_event", type_="check")
    op.create_check_constraint(
        "validation_event_type_valid", "validation_event", _NEW_VALIDATION_EVENTS
    )
    op.drop_constraint(
        "administrative_event_type_valid", "administrative_event", type_="check"
    )
    op.create_check_constraint(
        "administrative_event_type_valid",
        "administrative_event",
        _NEW_ADMINISTRATIVE_EVENTS,
    )


def downgrade() -> None:
    """Remove snapshots only when no new audit evidence would be discarded."""

    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM validation_event
                 WHERE event_type = 'administrative_rework'
            ) OR EXISTS (
                SELECT 1 FROM administrative_event
                 WHERE event_type = 'backend_results_rework_requested'
            ) THEN
                RAISE EXCEPTION
                    'cannot downgrade without discarding backend rework evidence';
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
        _OLD_ADMINISTRATIVE_EVENTS,
    )
    op.drop_constraint("validation_event_type_valid", "validation_event", type_="check")
    op.create_check_constraint(
        "validation_event_type_valid", "validation_event", _OLD_VALIDATION_EVENTS
    )
    op.drop_index("ix_assignment_backend_configuration", table_name="assignment")
    op.drop_constraint(
        "assignment_configuration_generation_nonnegative",
        "assignment",
        type_="check",
    )
    op.drop_column("assignment", "configuration_generation")
    op.drop_column("assignment", "configuration_fingerprint")
    op.drop_column("assignment", "backend_version")
