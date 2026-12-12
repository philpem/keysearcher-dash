"""Add integrity-policy state and append-only validation history.

Revision ID: c36e60cf7b31
Revises: 1ea7ef47a865
Create Date: 2026-12-12 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c36e60cf7b31"
down_revision: str | None = "1ea7ef47a865"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add assignment purpose, reputation, decisions and validation events."""

    op.drop_constraint("assignment_state_valid", "assignment", type_="check")
    op.create_check_constraint(
        "assignment_state_valid",
        "assignment",
        "state IN ('leased', 'completed', 'expired', 'cancelled', 'failed')",
    )
    op.drop_constraint("completion_outcome_valid", "completion_result", type_="check")
    op.create_check_constraint(
        "completion_outcome_valid",
        "completion_result",
        "outcome IN ('not_found', 'candidate_reported', 'execution_error')",
    )

    op.add_column(
        "work_unit",
        sa.Column(
            "validation_state",
            sa.String(length=24),
            server_default="unvalidated",
            nullable=False,
        ),
    )
    op.create_check_constraint(
        "work_unit_validation_state_valid",
        "work_unit",
        "validation_state IN ('unvalidated', 'pending_audit', 'validated', "
        "'disputed', 'quarantined')",
    )
    op.execute(
        "UPDATE work_unit SET validation_state = 'validated' "
        "WHERE validated_at IS NOT NULL"
    )
    op.alter_column("work_unit", "validation_state", server_default=None)
    op.add_column(
        "work_unit",
        sa.Column(
            "verification_priority",
            sa.Boolean(),
            server_default=sa.false(),
            nullable=False,
        ),
    )
    op.alter_column("work_unit", "verification_priority", server_default=None)

    op.add_column(
        "assignment",
        sa.Column(
            "purpose",
            sa.String(length=16),
            server_default="primary",
            nullable=False,
        ),
    )
    op.add_column(
        "assignment", sa.Column("backend_kind", sa.String(length=16), nullable=True)
    )
    op.add_column(
        "assignment", sa.Column("worker_version", sa.String(length=64), nullable=True)
    )
    op.execute(
        "UPDATE assignment SET backend_kind = executor.backend_kind, "
        "worker_version = executor.worker_version FROM executor "
        "WHERE assignment.executor_id = executor.id"
    )
    op.alter_column("assignment", "backend_kind", nullable=False)
    op.alter_column("assignment", "worker_version", nullable=False)
    op.create_check_constraint(
        "assignment_backend_valid",
        "assignment",
        "backend_kind IN ('cpu', 'cuda', 'fpga')",
    )
    op.create_check_constraint(
        "assignment_purpose_valid",
        "assignment",
        "purpose IN ('primary', 'qualification', 'audit', 'resolution', "
        "'reassignment')",
    )
    op.alter_column("assignment", "purpose", server_default=None)

    op.add_column(
        "completion_result",
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "completion_result",
        sa.Column("quarantined_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_table(
        "reputation_profile",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("backend_kind", sa.String(length=16), nullable=False),
        sa.Column("worker_version", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("successful_validations", sa.Integer(), nullable=False),
        sa.Column("failed_validations", sa.Integer(), nullable=False),
        sa.Column("last_successful_audit_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "failed_validations >= 0", name="reputation_failures_nonnegative"
        ),
        sa.CheckConstraint(
            "state IN ('probation', 'building', 'established', 'reset')",
            name="reputation_state_valid",
        ),
        sa.CheckConstraint(
            "successful_validations >= 0", name="reputation_successes_nonnegative"
        ),
        sa.ForeignKeyConstraint(["node_id"], ["node.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("node_id", "backend_kind", "worker_version"),
    )
    op.create_index(
        op.f("ix_reputation_profile_node_id"),
        "reputation_profile",
        ["node_id"],
    )
    op.create_table(
        "validation_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("work_unit_id", sa.Uuid(), nullable=False),
        sa.Column("completion_result_id", sa.Uuid()),
        sa.Column("reputation_profile_id", sa.Uuid()),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("previous_state", sa.String(length=24), nullable=False),
        sa.Column("new_state", sa.String(length=24), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('contributor_accepted', 'audit_requested', "
            "'qualification_match', 'qualification_mismatch', 'audit_match', "
            "'audit_mismatch', 'trusted_accepted', 'trusted_confirmation', "
            "'result_quarantined', 'trusted_resolution', 'trusted_conflict', "
            "'disputed_evidence', 'reputation_confirmed', 'reputation_reset')",
            name="validation_event_type_valid",
        ),
        sa.ForeignKeyConstraint(
            ["completion_result_id"],
            ["completion_result.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["reputation_profile_id"],
            ["reputation_profile.id"],
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(["work_unit_id"], ["work_unit.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_validation_event_completion_result_id"),
        "validation_event",
        ["completion_result_id"],
    )
    op.create_index(
        op.f("ix_validation_event_reputation_profile_id"),
        "validation_event",
        ["reputation_profile_id"],
    )
    op.create_index(
        op.f("ix_validation_event_work_unit_id"),
        "validation_event",
        ["work_unit_id"],
    )
    op.create_table(
        "security_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid()),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("scope", sa.String(length=200), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('idempotency_conflict')",
            name="security_event_type_valid",
        ),
        sa.ForeignKeyConstraint(["node_id"], ["node.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_security_event_node_id"), "security_event", ["node_id"])
    op.create_table(
        "administrative_event",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("target_id", sa.Uuid(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "event_type IN ('executor_trusted', 'node_revoked')",
            name="administrative_event_type_valid",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_administrative_event_target_id"),
        "administrative_event",
        ["target_id"],
    )


def downgrade() -> None:
    """Remove integrity-policy state while preserving worker evidence tables."""

    op.drop_constraint("completion_outcome_valid", "completion_result", type_="check")
    op.create_check_constraint(
        "completion_outcome_valid",
        "completion_result",
        "outcome IN ('not_found', 'candidate_reported')",
    )
    op.drop_constraint("assignment_state_valid", "assignment", type_="check")
    op.create_check_constraint(
        "assignment_state_valid",
        "assignment",
        "state IN ('leased', 'completed', 'expired', 'cancelled')",
    )
    op.drop_index(
        op.f("ix_administrative_event_target_id"),
        table_name="administrative_event",
    )
    op.drop_table("administrative_event")
    op.drop_index(op.f("ix_security_event_node_id"), table_name="security_event")
    op.drop_table("security_event")
    op.drop_index(
        op.f("ix_validation_event_work_unit_id"), table_name="validation_event"
    )
    op.drop_index(
        op.f("ix_validation_event_reputation_profile_id"),
        table_name="validation_event",
    )
    op.drop_index(
        op.f("ix_validation_event_completion_result_id"),
        table_name="validation_event",
    )
    op.drop_table("validation_event")
    op.drop_index(
        op.f("ix_reputation_profile_node_id"), table_name="reputation_profile"
    )
    op.drop_table("reputation_profile")
    op.drop_column("completion_result", "quarantined_at")
    op.drop_column("completion_result", "validated_at")
    op.drop_constraint("assignment_backend_valid", "assignment", type_="check")
    op.drop_column("assignment", "worker_version")
    op.drop_column("assignment", "backend_kind")
    op.drop_constraint("assignment_purpose_valid", "assignment", type_="check")
    op.drop_column("assignment", "purpose")
    op.drop_column("work_unit", "verification_priority")
    op.drop_constraint("work_unit_validation_state_valid", "work_unit", type_="check")
    op.drop_column("work_unit", "validation_state")
