"""Add immutable server-driven executor diagnostics.

Revision ID: d2c78bd31e64
Revises: b72b53d215f4
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2c78bd31e64"
down_revision: str | Sequence[str] | None = "b72b53d215f4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Track executor changes and retain their known-answer results."""

    op.add_column(
        "executor",
        sa.Column(
            "configuration_generation",
            sa.Integer(),
            nullable=False,
            server_default="0",
        ),
    )
    op.alter_column("executor", "configuration_generation", server_default=None)
    op.create_check_constraint(
        "executor_configuration_generation_nonnegative",
        "executor",
        "configuration_generation >= 0",
    )
    op.create_table(
        "diagnostic_result",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("executor_id", sa.Uuid(), nullable=False),
        sa.Column("configuration_generation", sa.Integer(), nullable=False),
        sa.Column("vector_id", sa.String(length=32), nullable=False),
        sa.Column("reported_outcome", sa.String(length=24), nullable=False),
        sa.Column("reported_candidate", sa.LargeBinary(length=7), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "configuration_generation >= 0",
            name="diagnostic_result_generation_nonnegative",
        ),
        sa.CheckConstraint(
            "reported_outcome IN ('not_found', 'candidate_reported')",
            name="diagnostic_result_outcome_valid",
        ),
        sa.CheckConstraint(
            "reported_candidate IS NULL OR octet_length(reported_candidate) = 7",
            name="diagnostic_result_candidate_length",
        ),
        sa.CheckConstraint(
            "(reported_outcome = 'not_found' AND reported_candidate IS NULL) OR "
            "(reported_outcome = 'candidate_reported' AND "
            "reported_candidate IS NOT NULL)",
            name="diagnostic_result_candidate_matches_outcome",
        ),
        sa.ForeignKeyConstraint(["executor_id"], ["executor.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("executor_id", "configuration_generation", "vector_id"),
    )
    op.create_index(
        op.f("ix_diagnostic_result_executor_id"),
        "diagnostic_result",
        ["executor_id"],
        unique=False,
    )


def downgrade() -> None:
    """Remove diagnostic evidence and executor generations."""

    op.drop_index(
        op.f("ix_diagnostic_result_executor_id"), table_name="diagnostic_result"
    )
    op.drop_table("diagnostic_result")
    op.drop_constraint(
        "executor_configuration_generation_nonnegative", "executor", type_="check"
    )
    op.drop_column("executor", "configuration_generation")
