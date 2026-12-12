"""Initial persistent campaign and traversal-shard representation.

Campaign configuration becomes immutable when activated. Traversal shards are an
ordered, complete partition generated at activation; workers receive adaptive
contiguous subdivisions as work units in later milestones.
"""

import datetime as dt
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Authoritative SQLAlchemy metadata for application migrations."""


class Campaign(Base):
    """One bounded CMD05 target and its immutable traversal configuration."""

    __tablename__ = "campaign"
    __table_args__ = (
        CheckConstraint("kind IN ('test', 'recovery')", name="campaign_kind_valid"),
        CheckConstraint(
            "state IN ('draft', 'active', 'paused', 'completed', 'cancelled')",
            name="campaign_state_valid",
        ),
        CheckConstraint("length(target) = 8", name="campaign_target_eight_bytes"),
        CheckConstraint("first_group >= 0", name="campaign_first_group_nonnegative"),
        CheckConstraint("end_group > first_group", name="campaign_range_nonempty"),
        CheckConstraint(
            "requested_work_seconds > 0", name="campaign_work_seconds_positive"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(160))
    kind: Mapped[str] = mapped_column(String(16))
    target: Mapped[bytes] = mapped_column(LargeBinary(8))
    first_group: Mapped[int] = mapped_column(BigInteger)
    end_group: Mapped[int] = mapped_column(BigInteger)
    traversal_order: Mapped[str] = mapped_column(String(32), default="sequential")
    traversal_seed: Mapped[bytes | None] = mapped_column(LargeBinary(32))
    schedule_hash: Mapped[bytes | None] = mapped_column(LargeBinary(32))
    work_generator_version: Mapped[int] = mapped_column(Integer, default=1)
    requested_work_seconds: Mapped[int] = mapped_column(Integer, default=900)
    state: Mapped[str] = mapped_column(String(16), default="draft")
    current_shard_order: Mapped[int] = mapped_column(Integer, default=0)
    current_group: Mapped[int | None] = mapped_column(BigInteger)
    allocated_candidates: Mapped[int] = mapped_column(BigInteger, default=0)
    validated_candidates: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        onupdate=lambda: dt.datetime.now(dt.UTC),
    )

    shards: Mapped[list["CampaignShard"]] = relationship(
        back_populates="campaign", cascade="all, delete-orphan"
    )


class CampaignShard(Base):
    """One immutable contiguous range in a campaign's traversal schedule."""

    __tablename__ = "campaign_shard"
    __table_args__ = (
        UniqueConstraint("campaign_id", "order_index"),
        CheckConstraint("order_index >= 0", name="campaign_shard_order_nonnegative"),
        CheckConstraint("first_group >= 0", name="campaign_shard_first_nonnegative"),
        CheckConstraint(
            "end_group > first_group", name="campaign_shard_range_nonempty"
        ),
        CheckConstraint(
            "candidate_count > 0", name="campaign_shard_candidates_positive"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign.id", ondelete="CASCADE"), index=True
    )
    order_index: Mapped[int] = mapped_column(Integer)
    first_group: Mapped[int] = mapped_column(BigInteger)
    end_group: Mapped[int] = mapped_column(BigInteger)
    candidate_count: Mapped[int] = mapped_column(BigInteger)

    campaign: Mapped[Campaign] = relationship(back_populates="shards")
