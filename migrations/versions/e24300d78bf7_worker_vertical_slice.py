"""worker vertical slice

Revision ID: e24300d78bf7
Revises: 0001_campaign_foundation
Create Date: 2026-12-12 16:54:49.684462
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e24300d78bf7"
down_revision: str | None = "0001_campaign_foundation"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add authenticated workers, leases, evidence and retry records."""

    op.create_index(
        "uq_campaign_one_active",
        "campaign",
        ["state"],
        unique=True,
        postgresql_where=sa.text("state = 'active'"),
    )
    op.create_table(
        "idempotency_record",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("scope", sa.String(length=200), nullable=False),
        sa.Column("idempotency_key", sa.Uuid(), nullable=False),
        sa.Column("request_digest", sa.LargeBinary(length=32), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("response_json", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("scope", "idempotency_key"),
    )
    op.create_table(
        "node",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("credential_digest", sa.LargeBinary(length=32), nullable=False),
        sa.Column("public_name", sa.String(length=80), nullable=True),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "first_accepted_result_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_table(
        "executor",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("node_id", sa.Uuid(), nullable=False),
        sa.Column("backend_kind", sa.String(length=16), nullable=False),
        sa.Column("worker_version", sa.String(length=64), nullable=False),
        sa.Column("measured_rate", sa.BigInteger(), nullable=True),
        sa.Column("trusted", sa.Boolean(), nullable=False),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "backend_kind IN ('cpu', 'cuda', 'fpga')", name="executor_backend_valid"
        ),
        sa.CheckConstraint(
            "measured_rate IS NULL OR measured_rate > 0", name="executor_rate_positive"
        ),
        sa.ForeignKeyConstraint(["node_id"], ["node.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_executor_node_id"), "executor", ["node_id"], unique=False)
    op.create_table(
        "work_unit",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("first_group", sa.BigInteger(), nullable=False),
        sa.Column("end_group", sa.BigInteger(), nullable=False),
        sa.Column("candidate_count", sa.BigInteger(), nullable=False),
        sa.Column("generator_version", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("candidate_count > 0", name="work_unit_candidates_positive"),
        sa.CheckConstraint("end_group > first_group", name="work_unit_range_nonempty"),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaign.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("campaign_id", "first_group", "end_group"),
    )
    op.create_index(
        op.f("ix_work_unit_campaign_id"), "work_unit", ["campaign_id"], unique=False
    )
    op.create_table(
        "assignment",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("work_unit_id", sa.Uuid(), nullable=False),
        sa.Column("executor_id", sa.Uuid(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("leased_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('leased', 'completed', 'expired', 'cancelled')",
            name="assignment_state_valid",
        ),
        sa.ForeignKeyConstraint(["executor_id"], ["executor.id"], ondelete="RESTRICT"),
        sa.ForeignKeyConstraint(["work_unit_id"], ["work_unit.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_assignment_executor_id"), "assignment", ["executor_id"], unique=False
    )
    op.create_index(
        op.f("ix_assignment_work_unit_id"), "assignment", ["work_unit_id"], unique=False
    )
    op.create_table(
        "candidate_report",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("assignment_id", sa.Uuid(), nullable=False),
        sa.Column("candidate_key", sa.LargeBinary(length=7), nullable=False),
        sa.Column("fibre_group", sa.BigInteger(), nullable=False),
        sa.Column("verification_state", sa.String(length=24), nullable=False),
        sa.Column("disclosed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "verification_state IN ('verified', 'invalid', 'outside_assignment')",
            name="candidate_verification_valid",
        ),
        sa.CheckConstraint(
            "length(candidate_key) = 7", name="candidate_key_seven_bytes"
        ),
        sa.ForeignKeyConstraint(
            ["assignment_id"], ["assignment.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_candidate_report_assignment_id"),
        "candidate_report",
        ["assignment_id"],
        unique=False,
    )
    op.create_table(
        "completion_result",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("assignment_id", sa.Uuid(), nullable=False),
        sa.Column("outcome", sa.String(length=24), nullable=False),
        sa.Column("candidates_tested", sa.BigInteger(), nullable=False),
        sa.Column("elapsed_ms", sa.BigInteger(), nullable=False),
        sa.Column("accepted", sa.Boolean(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "outcome IN ('not_found', 'candidate_reported')",
            name="completion_outcome_valid",
        ),
        sa.CheckConstraint(
            "candidates_tested >= 0", name="completion_candidates_nonnegative"
        ),
        sa.CheckConstraint("elapsed_ms >= 0", name="completion_elapsed_nonnegative"),
        sa.ForeignKeyConstraint(
            ["assignment_id"], ["assignment.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("assignment_id"),
    )


def downgrade() -> None:
    """Remove worker protocol state and its active-campaign guard."""

    op.drop_table("completion_result")
    op.drop_index(
        op.f("ix_candidate_report_assignment_id"), table_name="candidate_report"
    )
    op.drop_table("candidate_report")
    op.drop_index(op.f("ix_assignment_work_unit_id"), table_name="assignment")
    op.drop_index(op.f("ix_assignment_executor_id"), table_name="assignment")
    op.drop_table("assignment")
    op.drop_index(op.f("ix_work_unit_campaign_id"), table_name="work_unit")
    op.drop_table("work_unit")
    op.drop_index(op.f("ix_executor_node_id"), table_name="executor")
    op.drop_table("executor")
    op.drop_table("node")
    op.drop_table("idempotency_record")
    op.drop_index("uq_campaign_one_active", table_name="campaign")
