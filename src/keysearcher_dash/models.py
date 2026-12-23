"""Persistent control-plane domain model.

Campaign configuration becomes immutable when activated. Current traversal
schedules reconstruct their ordered partition from immutable policy; legacy
schedules retain materialised shard rows. Work units describe immutable candidate
intervals, while assignments record each executor attempt separately so late and
duplicated evidence is never lost.
"""

import datetime as dt
import uuid

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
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
        CheckConstraint(
            "shard_candidate_target > 0", name="campaign_shard_target_positive"
        ),
        CheckConstraint(
            "peak_active_workers >= 0", name="campaign_peak_workers_nonnegative"
        ),
        CheckConstraint(
            "peak_search_rate >= 0", name="campaign_peak_search_rate_nonnegative"
        ),
        Index(
            "uq_campaign_one_active",
            "state",
            unique=True,
            postgresql_where=text("state = 'active'"),
            sqlite_where=text("state = 'active'"),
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
    schedule_version: Mapped[int] = mapped_column(Integer, default=1)
    shard_candidate_target: Mapped[int] = mapped_column(
        BigInteger, default=100_000_000_000
    )
    work_generator_version: Mapped[int] = mapped_column(Integer, default=1)
    requested_work_seconds: Mapped[int] = mapped_column(Integer, default=900)
    state: Mapped[str] = mapped_column(String(16), default="draft")
    publicly_visible: Mapped[bool] = mapped_column(Boolean, default=False)
    current_shard_order: Mapped[int] = mapped_column(Integer, default=0)
    current_group: Mapped[int | None] = mapped_column(BigInteger)
    allocated_candidates: Mapped[int] = mapped_column(BigInteger, default=0)
    validated_candidates: Mapped[int] = mapped_column(BigInteger, default=0)
    peak_active_workers: Mapped[int] = mapped_column(Integer, default=0)
    peak_search_rate: Mapped[int] = mapped_column(BigInteger, default=0)
    completion_candidate_report_id: Mapped[uuid.UUID | None] = mapped_column(
        # This reference closes a domain-level cycle through work units and
        # assignments. Emit it as a separate constraint so metadata dependency
        # sorting still has a deterministic creation and teardown order.
        ForeignKey(
            "candidate_report.id",
            name="fk_campaign_completion_candidate_report_id",
            ondelete="SET NULL",
            use_alter=True,
        )
    )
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
    work_units: Mapped[list["WorkUnit"]] = relationship(back_populates="campaign")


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


class Node(Base):
    """One anonymous worker installation authenticated by a separate secret."""

    __tablename__ = "node"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    credential_digest: Mapped[bytes] = mapped_column(LargeBinary(32))
    public_name: Mapped[str | None] = mapped_column(String(80))
    public_description: Mapped[str | None] = mapped_column(String(240))
    administrator_name_override: Mapped[str | None] = mapped_column(String(80))
    profile_claim_digest: Mapped[bytes | None] = mapped_column(LargeBinary(32))
    profile_claim_expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    registered_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
    revoked_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    first_accepted_result_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )

    executors: Mapped[list["Executor"]] = relationship(
        back_populates="node", cascade="all, delete-orphan"
    )


class Executor(Base):
    """One independently schedulable compute backend owned by a node."""

    __tablename__ = "executor"
    __table_args__ = (
        CheckConstraint(
            "measured_rate IS NULL OR measured_rate > 0",
            name="executor_rate_positive",
        ),
        CheckConstraint(
            "configuration_generation >= 0",
            name="executor_configuration_generation_nonnegative",
        ),
        CheckConstraint(
            "session_generation >= 1",
            name="executor_session_generation_positive",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("node.id", ondelete="CASCADE"), index=True
    )
    backend_kind: Mapped[str] = mapped_column(String(16))
    worker_version: Mapped[str] = mapped_column(String(64))
    backend_version: Mapped[str] = mapped_column(String(64))
    configuration_fingerprint: Mapped[str] = mapped_column(String(128))
    hardware_model: Mapped[str | None] = mapped_column(String(80))
    measured_rate: Mapped[int | None] = mapped_column(BigInteger)
    configuration_generation: Mapped[int] = mapped_column(Integer, default=0)
    # A process or executor recovery re-registers this durable identity. The
    # generation lets assignment timing remain server-owned without changing
    # the worker protocol or treating ordinary HTTP retries as restarts.
    session_generation: Mapped[int] = mapped_column(Integer, default=1)
    trusted: Mapped[bool] = mapped_column(default=False)
    registered_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
    last_seen_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )

    node: Mapped[Node] = relationship(back_populates="executors")
    assignments: Mapped[list["Assignment"]] = relationship(back_populates="executor")
    diagnostic_results: Mapped[list["DiagnosticResult"]] = relationship(
        back_populates="executor", cascade="all, delete-orphan"
    )


class DiagnosticResult(Base):
    """Immutable result of one server-driven backend health check."""

    __tablename__ = "diagnostic_result"
    __table_args__ = (
        UniqueConstraint("executor_id", "configuration_generation", "vector_id"),
        CheckConstraint(
            "reported_outcome IN ('not_found', 'candidate_reported')",
            name="diagnostic_result_outcome_valid",
        ),
        CheckConstraint(
            "configuration_generation >= 0",
            name="diagnostic_result_generation_nonnegative",
        ),
        CheckConstraint(
            "reported_candidate IS NULL OR octet_length(reported_candidate) = 7",
            name="diagnostic_result_candidate_length",
        ),
        CheckConstraint(
            "(reported_outcome = 'not_found' AND reported_candidate IS NULL) OR "
            "(reported_outcome = 'candidate_reported' AND "
            "reported_candidate IS NOT NULL)",
            name="diagnostic_result_candidate_matches_outcome",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    executor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("executor.id", ondelete="CASCADE"), index=True
    )
    configuration_generation: Mapped[int] = mapped_column(Integer)
    backend_version: Mapped[str] = mapped_column(String(64))
    configuration_fingerprint: Mapped[str] = mapped_column(String(128))
    vector_id: Mapped[str] = mapped_column(String(32))
    reported_outcome: Mapped[str] = mapped_column(String(24))
    reported_candidate: Mapped[bytes | None] = mapped_column(LargeBinary(7))
    passed: Mapped[bool] = mapped_column()
    completed_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )

    executor: Mapped[Executor] = relationship(back_populates="diagnostic_results")


class WorkUnit(Base):
    """Immutable candidate interval that can have multiple assignment attempts."""

    __tablename__ = "work_unit"
    __table_args__ = (
        CheckConstraint("end_group > first_group", name="work_unit_range_nonempty"),
        CheckConstraint("candidate_count > 0", name="work_unit_candidates_positive"),
        CheckConstraint(
            "validation_state IN ('unvalidated', 'pending_audit', 'validated', "
            "'disputed', 'quarantined')",
            name="work_unit_validation_state_valid",
        ),
        UniqueConstraint("campaign_id", "first_group", "end_group"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    campaign_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("campaign.id", ondelete="CASCADE"), index=True
    )
    first_group: Mapped[int] = mapped_column(BigInteger)
    end_group: Mapped[int] = mapped_column(BigInteger)
    candidate_count: Mapped[int] = mapped_column(BigInteger)
    generator_version: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
    validated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    validation_state: Mapped[str] = mapped_column(String(24), default="unvalidated")
    verification_priority: Mapped[bool] = mapped_column(default=False)

    campaign: Mapped[Campaign] = relationship(back_populates="work_units")
    assignments: Mapped[list["Assignment"]] = relationship(back_populates="work_unit")


class Assignment(Base):
    """One leased attempt to compute a work unit on one executor."""

    __tablename__ = "assignment"
    __table_args__ = (
        CheckConstraint(
            "state IN ('leased', 'completed', 'expired', 'cancelled', 'failed')",
            name="assignment_state_valid",
        ),
        CheckConstraint(
            "purpose IN ('primary', 'qualification', 'audit', 'resolution', "
            "'reassignment')",
            name="assignment_purpose_valid",
        ),
        CheckConstraint(
            "configuration_generation >= 0",
            name="assignment_configuration_generation_nonnegative",
        ),
        CheckConstraint(
            "executor_session_generation >= 1",
            name="assignment_executor_session_generation_positive",
        ),
        Index(
            "ix_assignment_backend_configuration",
            "backend_kind",
            "backend_version",
            "configuration_fingerprint",
        ),
        # Active leases are bounded, while completed assignment history grows
        # throughout a campaign. Telemetry and expiry processing start from this
        # index so routine operations do not scan that historical evidence.
        Index(
            "ix_assignment_state_lease_expires_at",
            "state",
            "lease_expires_at",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("work_unit.id", ondelete="CASCADE"), index=True
    )
    executor_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("executor.id", ondelete="RESTRICT"), index=True
    )
    state: Mapped[str] = mapped_column(String(16), default="leased")
    purpose: Mapped[str] = mapped_column(String(16), default="primary")
    backend_kind: Mapped[str] = mapped_column(String(16))
    worker_version: Mapped[str] = mapped_column(String(64))
    backend_version: Mapped[str] = mapped_column(String(64))
    configuration_fingerprint: Mapped[str] = mapped_column(String(128))
    configuration_generation: Mapped[int] = mapped_column(Integer)
    executor_session_generation: Mapped[int] = mapped_column(Integer, default=1)
    leased_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
    lease_expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    last_heartbeat_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))

    work_unit: Mapped[WorkUnit] = relationship(back_populates="assignments")
    executor: Mapped[Executor] = relationship(back_populates="assignments")
    completion: Mapped["CompletionResult | None"] = relationship(
        back_populates="assignment", uselist=False
    )


class CompletionResult(Base):
    """Immutable full-range completion evidence submitted for an assignment."""

    __tablename__ = "completion_result"
    __table_args__ = (
        CheckConstraint(
            "outcome IN ('not_found', 'candidate_reported', 'execution_error')",
            name="completion_outcome_valid",
        ),
        CheckConstraint("elapsed_ms >= 0", name="completion_elapsed_nonnegative"),
        CheckConstraint(
            "candidates_tested >= 0", name="completion_candidates_nonnegative"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignment.id", ondelete="CASCADE"), unique=True
    )
    outcome: Mapped[str] = mapped_column(String(24))
    candidates_tested: Mapped[int] = mapped_column(BigInteger)
    elapsed_ms: Mapped[int] = mapped_column(BigInteger)
    accepted: Mapped[bool] = mapped_column(default=False)
    validated_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    quarantined_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )

    assignment: Mapped[Assignment] = relationship(back_populates="completion")


class ReputationProfile(Base):
    """Validation history for one node, backend kind and worker version."""

    __tablename__ = "reputation_profile"
    __table_args__ = (
        UniqueConstraint("node_id", "backend_kind", "worker_version"),
        CheckConstraint(
            "state IN ('probation', 'building', 'established', 'reset')",
            name="reputation_state_valid",
        ),
        CheckConstraint(
            "successful_validations >= 0", name="reputation_successes_nonnegative"
        ),
        CheckConstraint(
            "failed_validations >= 0", name="reputation_failures_nonnegative"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    node_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("node.id", ondelete="CASCADE"), index=True
    )
    backend_kind: Mapped[str] = mapped_column(String(16))
    worker_version: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(16), default="probation")
    successful_validations: Mapped[int] = mapped_column(Integer, default=0)
    failed_validations: Mapped[int] = mapped_column(Integer, default=0)
    last_successful_audit_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: dt.datetime.now(dt.UTC),
        onupdate=lambda: dt.datetime.now(dt.UTC),
    )


class ValidationEvent(Base):
    """Append-only explanation of an integrity-policy state transition."""

    __tablename__ = "validation_event"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('contributor_accepted', 'audit_requested', "
            "'qualification_match', 'qualification_mismatch', 'audit_match', "
            "'audit_mismatch', 'trusted_accepted', 'trusted_confirmation', "
            "'result_quarantined', 'trusted_resolution', 'trusted_conflict', "
            "'disputed_evidence', 'reputation_confirmed', 'reputation_reset', "
            "'administrative_rework')",
            name="validation_event_type_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    work_unit_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("work_unit.id", ondelete="CASCADE"), index=True
    )
    completion_result_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("completion_result.id", ondelete="SET NULL"), index=True
    )
    reputation_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("reputation_profile.id", ondelete="SET NULL"), index=True
    )
    event_type: Mapped[str] = mapped_column(String(32))
    previous_state: Mapped[str] = mapped_column(String(24))
    new_state: Mapped[str] = mapped_column(String(24))
    detail: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )


class SecurityEvent(Base):
    """Security-relevant protocol misuse without sensitive request content."""

    __tablename__ = "security_event"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('idempotency_conflict')",
            name="security_event_type_valid",
        ),
        Index(
            "ix_security_event_coalesce",
            "node_id",
            "event_type",
            "scope",
            "created_at",
        ),
        Index("ix_security_event_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    node_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("node.id", ondelete="SET NULL"), index=True
    )
    event_type: Mapped[str] = mapped_column(String(32))
    scope: Mapped[str] = mapped_column(String(200))
    detail: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )


class AdministrativeEvent(Base):
    """Append-only record of security-sensitive CLI state changes."""

    __tablename__ = "administrative_event"
    __table_args__ = (
        CheckConstraint(
            "event_type IN ('campaign_created', 'campaign_activated', "
            "'campaign_paused', 'campaign_resumed', 'campaign_cancelled', "
            "'campaign_completed', 'campaign_coverage_reconciled', "
            "'campaign_published', 'campaign_unpublished', "
            "'candidate_disclosed', 'executor_trusted', 'executor_untrusted', "
            "'node_revoked', 'node_public_name_changed', "
            "'node_public_profile_changed', "
            "'node_public_profile_moderated', "
            "'backend_results_rework_requested')",
            name="administrative_event_type_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    event_type: Mapped[str] = mapped_column(String(32))
    target_id: Mapped[uuid.UUID] = mapped_column(index=True)
    detail: Mapped[str] = mapped_column(Text, default="{}")
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )


class CandidateReport(Base):
    """A candidate retained privately with authoritative server verification."""

    __tablename__ = "candidate_report"
    __table_args__ = (
        CheckConstraint("length(candidate_key) = 7", name="candidate_key_seven_bytes"),
        CheckConstraint(
            "verification_state IN ('verified', 'invalid', 'outside_assignment')",
            name="candidate_verification_valid",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    assignment_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("assignment.id", ondelete="CASCADE"), index=True
    )
    candidate_key: Mapped[bytes] = mapped_column(LargeBinary(7))
    fibre_group: Mapped[int] = mapped_column(BigInteger)
    verification_state: Mapped[str] = mapped_column(String(24))
    disclosed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )


class IdempotencyRecord(Base):
    """Stored outcome of one mutation, bound to its request content and owner."""

    __tablename__ = "idempotency_record"
    __table_args__ = (
        UniqueConstraint("scope", "idempotency_key"),
        Index("ix_idempotency_record_created_at", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    scope: Mapped[str] = mapped_column(String(200))
    idempotency_key: Mapped[uuid.UUID] = mapped_column()
    request_digest: Mapped[bytes] = mapped_column(LargeBinary(32))
    response_status: Mapped[int] = mapped_column(Integer)
    response_json: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: dt.datetime.now(dt.UTC)
    )
