"""Add executor backend and configuration identity.

Revision ID: f806a073c3dd
Revises: d2c78bd31e64
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f806a073c3dd"
down_revision: str | Sequence[str] | None = "d2c78bd31e64"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Retain the claims used to decide when diagnostics must be repeated."""

    op.add_column(
        "executor",
        sa.Column("backend_version", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "executor",
        sa.Column("configuration_fingerprint", sa.String(length=128), nullable=True),
    )
    # Existing rows predate the distinction. The worker release is the least
    # surprising backend identity, while the explicit legacy marker makes the
    # absence of a real configuration claim visible to operators.
    op.execute("UPDATE executor SET backend_version = worker_version")
    op.execute("UPDATE executor SET configuration_fingerprint = 'legacy'")
    op.alter_column("executor", "backend_version", nullable=False)
    op.alter_column("executor", "configuration_fingerprint", nullable=False)
    op.add_column(
        "diagnostic_result",
        sa.Column("backend_version", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "diagnostic_result",
        sa.Column("configuration_fingerprint", sa.String(length=128), nullable=True),
    )
    op.execute(
        "UPDATE diagnostic_result SET backend_version = executor.backend_version, "
        "configuration_fingerprint = executor.configuration_fingerprint "
        "FROM executor WHERE diagnostic_result.executor_id = executor.id"
    )
    op.alter_column("diagnostic_result", "backend_version", nullable=False)
    op.alter_column("diagnostic_result", "configuration_fingerprint", nullable=False)


def downgrade() -> None:
    """Remove executor configuration identity."""

    op.drop_column("diagnostic_result", "configuration_fingerprint")
    op.drop_column("diagnostic_result", "backend_version")
    op.drop_column("executor", "configuration_fingerprint")
    op.drop_column("executor", "backend_version")
