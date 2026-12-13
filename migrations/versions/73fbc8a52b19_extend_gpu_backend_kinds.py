"""Extend persisted backend kinds for AMD and Intel GPU providers.

Revision ID: 73fbc8a52b19
Revises: f806a073c3dd
"""

from collections.abc import Sequence

from alembic import op

revision: str = "73fbc8a52b19"
down_revision: str | Sequence[str] | None = "f806a073c3dd"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ORIGINAL_BACKEND_CHECK = "backend_kind IN ('cpu', 'cuda', 'fpga')"
_EXTENDED_BACKEND_CHECK = "backend_kind IN ('cpu', 'cuda', 'fpga', 'hip', 'sycl')"


def _replace_backend_constraints(check_sql: str) -> None:
    """Replace both persisted backend constraints in one migration transaction."""

    op.drop_constraint("assignment_backend_valid", "assignment", type_="check")
    op.drop_constraint("executor_backend_valid", "executor", type_="check")
    op.create_check_constraint(
        "executor_backend_valid", "executor", condition=check_sql
    )
    op.create_check_constraint(
        "assignment_backend_valid", "assignment", condition=check_sql
    )


def upgrade() -> None:
    """Allow HIP and SYCL executors to retain independent policy evidence."""

    _replace_backend_constraints(_EXTENDED_BACKEND_CHECK)


def downgrade() -> None:
    """Restore the original constraint when no extended-provider rows exist."""

    # Refuse a lossy downgrade. PostgreSQL reports the affected table clearly,
    # and Alembic leaves the transaction unchanged for operator intervention.
    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM executor "
        "WHERE backend_kind IN ('hip', 'sycl')) OR "
        "EXISTS (SELECT 1 FROM assignment "
        "WHERE backend_kind IN ('hip', 'sycl')) THEN "
        "RAISE EXCEPTION 'cannot remove HIP/SYCL backend kinds while rows use them'; "
        "END IF; END $$"
    )
    _replace_backend_constraints(_ORIGINAL_BACKEND_CHECK)
