"""Track executor sessions for assignment timing eligibility.

Revision ID: 5b0e3c7d9a12
Revises: a81e6c4d2f90
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b0e3c7d9a12"
down_revision: str | Sequence[str] | None = "a81e6c4d2f90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Bind every assignment to the executor session which received it."""

    op.add_column(
        "executor",
        sa.Column(
            "session_generation",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.create_check_constraint(
        "executor_session_generation_positive",
        "executor",
        "session_generation >= 1",
    )
    op.add_column(
        "assignment",
        sa.Column(
            "executor_session_generation",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
    )
    op.create_check_constraint(
        "assignment_executor_session_generation_positive",
        "assignment",
        "executor_session_generation >= 1",
    )
    op.alter_column("executor", "session_generation", server_default=None)
    op.alter_column("assignment", "executor_session_generation", server_default=None)


def downgrade() -> None:
    """Remove executor-session timing provenance."""

    op.drop_constraint(
        "assignment_executor_session_generation_positive",
        "assignment",
        type_="check",
    )
    op.drop_column("assignment", "executor_session_generation")
    op.drop_constraint(
        "executor_session_generation_positive", "executor", type_="check"
    )
    op.drop_column("executor", "session_generation")
