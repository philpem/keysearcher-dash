"""Accept bounded provider-owned backend identifiers.

Revision ID: a81e6c4d2f90
Revises: d4e1f6a2c903
"""

from collections.abc import Sequence

from alembic import op

revision: str = "a81e6c4d2f90"
down_revision: str | Sequence[str] | None = "d4e1f6a2c903"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PREVIOUS_BACKEND_CHECK = "backend_kind IN ('cpu', 'cuda', 'fpga', 'hip', 'sycl')"


def upgrade() -> None:
    """Move provider-name validation to the worker protocol boundary."""

    # The application validates a bounded lowercase identifier before any
    # insert. Removing these enumerations avoids a schema migration for every
    # qualification provider while retaining the VARCHAR(16) storage bound.
    op.drop_constraint("assignment_backend_valid", "assignment", type_="check")
    op.drop_constraint("executor_backend_valid", "executor", type_="check")


def downgrade() -> None:
    """Restore the historical allow-list when all rows fit it."""

    op.execute(
        "DO $$ BEGIN "
        "IF EXISTS (SELECT 1 FROM executor WHERE backend_kind NOT IN "
        "('cpu', 'cuda', 'fpga', 'hip', 'sycl')) OR "
        "EXISTS (SELECT 1 FROM assignment WHERE backend_kind NOT IN "
        "('cpu', 'cuda', 'fpga', 'hip', 'sycl')) THEN "
        "RAISE EXCEPTION 'cannot restore fixed backend kinds while extension rows exist'; "
        "END IF; END $$"
    )
    op.create_check_constraint(
        "executor_backend_valid", "executor", condition=_PREVIOUS_BACKEND_CHECK
    )
    op.create_check_constraint(
        "assignment_backend_valid", "assignment", condition=_PREVIOUS_BACKEND_CHECK
    )
