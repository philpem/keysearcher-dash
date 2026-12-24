"""Invalidate timing for assignments leased before session tracking.

Revision ID: e7d4c9b1a3f6
Revises: 5b0e3c7d9a12
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e7d4c9b1a3f6"
down_revision: str | Sequence[str] | None = "5b0e3c7d9a12"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Start a new timing epoch for every existing executor.

    The session-generation migration backfilled both executors and existing
    assignments with generation 1. A worker that had already resumed an
    assignment before that migration would still compare equal on completion,
    allowing a partial-duration sample to replace the measured rate. Advancing
    every executor marks all pre-existing leases as ineligible for rate updates;
    assignments leased afterwards snapshot the new generation.
    """

    op.execute("UPDATE executor SET session_generation = session_generation + 1")


def downgrade() -> None:
    """Leave generations unchanged because merging sessions is unsafe."""

    # Generation values are timing provenance, not reversible schema state.
    # Decrementing could make an old lease appear to belong to a newer session.
    pass
