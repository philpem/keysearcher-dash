"""Add indexes for bounded worker protocol retention.

Revision ID: 9c4f2a8b7d11
Revises: c0a8b9d2e4f1
Create Date: 2026-12-14
"""

from collections.abc import Sequence

from alembic import op

revision: str = "9c4f2a8b7d11"
down_revision: str | None = "c0a8b9d2e4f1"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Index retention cutoffs and recent conflict-event lookups."""

    op.create_index(
        "ix_idempotency_record_created_at",
        "idempotency_record",
        ["created_at"],
    )
    op.create_index(
        "ix_security_event_coalesce",
        "security_event",
        ["node_id", "event_type", "scope", "created_at"],
    )
    op.create_index(
        "ix_security_event_created_at",
        "security_event",
        ["created_at"],
    )


def downgrade() -> None:
    """Remove worker protocol retention indexes."""

    op.drop_index("ix_security_event_created_at", table_name="security_event")
    op.drop_index("ix_security_event_coalesce", table_name="security_event")
    op.drop_index("ix_idempotency_record_created_at", table_name="idempotency_record")
