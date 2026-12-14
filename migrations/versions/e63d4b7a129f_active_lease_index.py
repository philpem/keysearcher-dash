"""Index current and expired assignment lease lookups.

Revision ID: e63d4b7a129f
Revises: 9c4f2a8b7d11
Create Date: 2026-12-14
"""

from collections.abc import Sequence

from alembic import op

revision: str = "e63d4b7a129f"
down_revision: str | None = "9c4f2a8b7d11"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Index bounded active-lease and lease-expiry queries."""

    op.create_index(
        "ix_assignment_state_lease_expires_at",
        "assignment",
        ["state", "lease_expires_at"],
    )


def downgrade() -> None:
    """Remove the active-lease lookup index."""

    op.drop_index(
        "ix_assignment_state_lease_expires_at",
        table_name="assignment",
    )
