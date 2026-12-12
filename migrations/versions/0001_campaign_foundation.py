"""Create campaign and traversal-shard tables.

Revision ID: 0001_campaign_foundation
Revises: None
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_campaign_foundation"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Install the initial immutable campaign schedule representation."""

    op.create_table(
        "campaign",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.String(length=64), nullable=False),
        sa.Column("display_name", sa.String(length=160), nullable=False),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("target", sa.LargeBinary(length=8), nullable=False),
        sa.Column("first_group", sa.BigInteger(), nullable=False),
        sa.Column("end_group", sa.BigInteger(), nullable=False),
        sa.Column("traversal_order", sa.String(length=32), nullable=False),
        sa.Column("traversal_seed", sa.LargeBinary(length=32), nullable=True),
        sa.Column("schedule_hash", sa.LargeBinary(length=32), nullable=True),
        sa.Column("work_generator_version", sa.Integer(), nullable=False),
        sa.Column("requested_work_seconds", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("current_shard_order", sa.Integer(), nullable=False),
        sa.Column("current_group", sa.BigInteger(), nullable=True),
        sa.Column("allocated_candidates", sa.BigInteger(), nullable=False),
        sa.Column("validated_candidates", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("end_group > first_group", name="campaign_range_nonempty"),
        sa.CheckConstraint("first_group >= 0", name="campaign_first_group_nonnegative"),
        sa.CheckConstraint("kind IN ('test', 'recovery')", name="campaign_kind_valid"),
        sa.CheckConstraint(
            "requested_work_seconds > 0", name="campaign_work_seconds_positive"
        ),
        sa.CheckConstraint(
            "state IN ('draft', 'active', 'paused', 'completed', 'cancelled')",
            name="campaign_state_valid",
        ),
        sa.CheckConstraint("length(target) = 8", name="campaign_target_eight_bytes"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("slug"),
    )
    op.create_table(
        "campaign_shard",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("campaign_id", sa.Uuid(), nullable=False),
        sa.Column("order_index", sa.Integer(), nullable=False),
        sa.Column("first_group", sa.BigInteger(), nullable=False),
        sa.Column("end_group", sa.BigInteger(), nullable=False),
        sa.Column("candidate_count", sa.BigInteger(), nullable=False),
        sa.CheckConstraint(
            "candidate_count > 0", name="campaign_shard_candidates_positive"
        ),
        sa.CheckConstraint("first_group >= 0", name="campaign_shard_first_nonnegative"),
        sa.CheckConstraint("order_index >= 0", name="campaign_shard_order_nonnegative"),
        sa.CheckConstraint(
            "end_group > first_group", name="campaign_shard_range_nonempty"
        ),
        sa.ForeignKeyConstraint(["campaign_id"], ["campaign.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("campaign_id", "order_index"),
    )
    op.create_index(
        op.f("ix_campaign_shard_campaign_id"),
        "campaign_shard",
        ["campaign_id"],
        unique=False,
    )


def downgrade() -> None:
    """Remove the initial campaign schema."""

    op.drop_index(op.f("ix_campaign_shard_campaign_id"), table_name="campaign_shard")
    op.drop_table("campaign_shard")
    op.drop_table("campaign")
