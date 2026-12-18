"""PostgreSQL integration tests for the SSH administration boundary.

These scenarios use Flask's CLI runner, the same command surface invoked by the
production Compose wrapper. They verify lifecycle guards, retry-safe trust
changes, credential-free inspection output and append-only administrative events.
"""

import datetime as dt
import json
import uuid

from sqlalchemy import func, select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Campaign,
    CampaignShard,
    CompletionResult,
    DiagnosticResult,
    Executor,
    Node,
    ValidationEvent,
    WorkUnit,
)


def _create_campaign(runner, slug: str = "admin-test") -> None:
    result = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            slug,
            "--name",
            "Administration test",
            "--kind",
            "test",
            "--target",
            "d79f844a0369d048",
            "--first-group",
            "5090331686",
            "--end-group",
            "5090331688",
            "--work-seconds",
            "1",
        ]
    )
    assert result.exit_code == 0, result.output


def test_campaign_lifecycle_is_inspectable_and_audited(postgres_app) -> None:
    runner = postgres_app.test_cli_runner()
    _create_campaign(runner)

    listing = runner.invoke(args=["campaign-list"])
    assert listing.exit_code == 0, listing.output
    assert "peak_active_workers\tpeak_search_rate" in listing.output
    assert "admin-test\tdraft\ttest" in listing.output
    status = runner.invoke(args=["campaign-status", "admin-test"])
    assert status.exit_code == 0, status.output
    assert "target: d79f844a0369d048" in status.output
    assert "schedule_hash: not-activated" in status.output
    assert "peak_search_rate: 0" in status.output

    for command in ["campaign-activate", "campaign-pause", "campaign-resume"]:
        result = runner.invoke(args=[command, "admin-test"])
        assert result.exit_code == 0, result.output
    repeated_activation = runner.invoke(args=["campaign-activate", "admin-test"])
    assert repeated_activation.exit_code == 0, repeated_activation.output
    assert "campaign already active" in repeated_activation.output
    repeated_pause = runner.invoke(args=["campaign-pause", "admin-test"])
    assert repeated_pause.exit_code == 0, repeated_pause.output
    repeated_pause = runner.invoke(args=["campaign-pause", "admin-test"])
    assert repeated_pause.exit_code == 0, repeated_pause.output
    cancelled = runner.invoke(args=["campaign-cancel", "admin-test"])
    assert cancelled.exit_code == 0, cancelled.output
    invalid_resume = runner.invoke(args=["campaign-resume", "admin-test"])
    assert invalid_resume.exit_code == 1
    assert "campaign must be in one of [paused], not cancelled" in invalid_resume.output

    events = runner.invoke(args=["administrative-event-list"])
    assert events.exit_code == 0, events.output
    expected_event_counts = {
        "campaign_created": 1,
        "campaign_activated": 1,
        "campaign_paused": 2,
        "campaign_resumed": 1,
        "campaign_cancelled": 1,
    }
    for event_type, expected_count in expected_event_counts.items():
        assert events.output.count(event_type) == expected_count


def test_full_permuted_campaign_activation_does_not_materialise_shards(
    postgres_app,
) -> None:
    """Production-scale activation stores policy, not one row per range."""

    runner = postgres_app.test_cli_runner()
    created = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "lazy-full-space",
            "--name",
            "Lazy full-space schedule",
            "--kind",
            "recovery",
            "--target",
            "a0860c284e94b9b6",
            "--first-group",
            "0",
            "--end-group",
            "34158804736",
            "--traversal-order",
            "permuted",
            "--shard-candidates",
            "100000000000",
        ]
    )
    assert created.exit_code == 0, created.output
    activated = runner.invoke(args=["campaign-activate", "lazy-full-space"])
    assert activated.exit_code == 0, activated.output

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "lazy-full-space")
        )
        assert campaign is not None
        assert campaign.schedule_version == 2
        assert campaign.traversal_seed is not None
        assert campaign.schedule_hash is not None
        assert database.session.scalar(select(func.count(CampaignShard.id))) == 0

        event = database.session.scalar(
            select(AdministrativeEvent).where(
                AdministrativeEvent.event_type == "campaign_activated"
            )
        )
        assert event is not None
        assert json.loads(event.detail) == {
            "schedule_hash": campaign.schedule_hash.hex(),
            "schedule_version": 2,
            "shard_count": 720576,
            "traversal_order": "permuted",
        }


def test_paused_campaign_coverage_can_be_reconciled_and_is_audited(
    postgres_app,
) -> None:
    runner = postgres_app.test_cli_runner()
    _create_campaign(runner, "coverage-repair")
    activation = runner.invoke(args=["campaign-activate", "coverage-repair"])
    assert activation.exit_code == 0, activation.output

    active_attempt = runner.invoke(
        args=["campaign-reconcile-coverage", "coverage-repair"]
    )
    assert active_attempt.exit_code == 1
    assert "pause the campaign before reconciliation" in active_attempt.output
    paused = runner.invoke(args=["campaign-pause", "coverage-repair"])
    assert paused.exit_code == 0, paused.output

    now = dt.datetime(2026, 12, 13, tzinfo=dt.UTC)
    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "coverage-repair")
        )
        assert campaign is not None
        campaign.validated_candidates = 11
        database.session.add_all(
            [
                WorkUnit(
                    campaign=campaign,
                    first_group=campaign.first_group,
                    end_group=campaign.first_group + 1,
                    candidate_count=11,
                    generator_version=1,
                    validated_at=now,
                    validation_state="validated",
                ),
                WorkUnit(
                    campaign=campaign,
                    first_group=campaign.first_group + 1,
                    end_group=campaign.first_group + 2,
                    candidate_count=22,
                    generator_version=1,
                    validated_at=now,
                    validation_state="validated",
                ),
            ]
        )
        database.session.commit()

    repaired = runner.invoke(args=["campaign-reconcile-coverage", "coverage-repair"])
    assert repaired.exit_code == 0, repaired.output
    assert ": 11 -> 33" in repaired.output
    repeated = runner.invoke(args=["campaign-reconcile-coverage", "coverage-repair"])
    assert repeated.exit_code == 0, repeated.output
    assert "coverage already consistent: 33" in repeated.output

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "coverage-repair")
        )
        assert campaign is not None
        assert campaign.validated_candidates == 33
        events = list(
            database.session.scalars(
                select(AdministrativeEvent).where(
                    AdministrativeEvent.event_type == "campaign_coverage_reconciled"
                )
            )
        )
        assert len(events) == 1
        assert json.loads(events[0].detail) == {
            "new_validated_candidates": 33,
            "previous_validated_candidates": 11,
            "validated_work_units": 2,
        }


def test_node_and_executor_inspection_omits_credentials_and_trust_is_retry_safe(
    postgres_app,
) -> None:
    node_id = uuid.uuid4()
    executor_id = uuid.uuid4()
    now = dt.datetime(2026, 12, 12, tzinfo=dt.UTC)
    credential_digest = bytes(range(32))
    with postgres_app.app_context():
        node = Node(
            id=node_id,
            credential_digest=credential_digest,
            public_name="staging\nCPU\x1b[31m",
            registered_at=now,
        )
        database.session.add(node)
        database.session.add(
            Executor(
                id=executor_id,
                node=node,
                backend_kind="cpu",
                worker_version="admin-test/1\tforged-column",
                backend_version="cpu-test-v1",
                configuration_fingerprint="cpu-test-v1.threads-1",
                measured_rate=1234,
                registered_at=now,
                last_seen_at=now,
            )
        )
        database.session.commit()
        database.session.add(
            DiagnosticResult(
                executor_id=executor_id,
                configuration_generation=0,
                backend_version="cpu-test-v1",
                configuration_fingerprint="cpu-test-v1.threads-1",
                vector_id="known-negative-v1",
                reported_outcome="not_found",
                reported_candidate=None,
                passed=True,
                completed_at=now,
            )
        )
        database.session.commit()

    runner = postgres_app.test_cli_runner()
    default_node_listing = runner.invoke(args=["node-list"])
    assert default_node_listing.exit_code != 0
    assert "no active campaign exists" in default_node_listing.output
    node_listing = runner.invoke(args=["node-list", "--all-campaigns"])
    assert node_listing.exit_code == 0, node_listing.output
    assert str(node_id) in node_listing.output
    assert "staging CPU [31m" in node_listing.output
    assert "staging\nCPU" not in node_listing.output
    assert credential_digest.hex() not in node_listing.output
    executor_listing = runner.invoke(args=["executor-list", str(executor_id)])
    assert executor_listing.exit_code == 0, executor_listing.output
    assert str(executor_id) in executor_listing.output
    assert "admin-test/1 forged-column" in executor_listing.output
    assert "admin-test/1\tforged-column" not in executor_listing.output
    assert "1234" in executor_listing.output
    assert "\t0\tfalse\t" in executor_listing.output
    missing_executor_selection = runner.invoke(args=["executor-list"])
    assert missing_executor_selection.exit_code == 2
    assert "provide an EXECUTOR_ID or --all" in missing_executor_selection.output
    diagnostic_listing = runner.invoke(
        args=["diagnostic-result-list", "--executor", str(executor_id)]
    )
    assert diagnostic_listing.exit_code == 0, diagnostic_listing.output
    assert "known-negative-v1\tnot_found\t-\ttrue" in diagnostic_listing.output

    trusted = runner.invoke(args=["executor-trust", str(executor_id)])
    assert trusted.exit_code == 0, trusted.output
    repeated_trust = runner.invoke(args=["executor-trust", str(executor_id)])
    assert repeated_trust.exit_code == 0, repeated_trust.output
    assert "already trusted" in repeated_trust.output
    untrusted = runner.invoke(args=["executor-untrust", str(executor_id)])
    assert untrusted.exit_code == 0, untrusted.output
    repeated_untrust = runner.invoke(args=["executor-untrust", str(executor_id)])
    assert repeated_untrust.exit_code == 0, repeated_untrust.output
    assert "already untrusted" in repeated_untrust.output
    revoked = runner.invoke(args=["node-revoke", str(node_id)])
    assert revoked.exit_code == 0, revoked.output
    repeated_revoke = runner.invoke(args=["node-revoke", str(node_id)])
    assert repeated_revoke.exit_code == 0, repeated_revoke.output
    assert "already revoked" in repeated_revoke.output

    with postgres_app.app_context():
        event_types = list(
            database.session.scalars(
                select(AdministrativeEvent.event_type).order_by(
                    AdministrativeEvent.created_at, AdministrativeEvent.id
                )
            )
        )
        assert event_types.count("executor_trusted") == 1
        assert event_types.count("executor_untrusted") == 1
        assert event_types.count("node_revoked") == 1


def test_active_campaign_node_listing_and_batch_trust_are_operational(
    postgres_app,
) -> None:
    """Operators can isolate campaign nodes and review their executor trust."""

    runner = postgres_app.test_cli_runner()
    _create_campaign(runner, "active-node-list")
    activated = runner.invoke(args=["campaign-activate", "active-node-list"])
    assert activated.exit_code == 0, activated.output

    active_node_id = uuid.uuid4()
    inactive_node_id = uuid.uuid4()
    active_executor_ids = [uuid.uuid4(), uuid.uuid4()]
    now = postgres_app.config["TIME_PROVIDER"]()
    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "active-node-list")
        )
        assert campaign is not None
        active_node = Node(id=active_node_id, credential_digest=bytes(32))
        inactive_node = Node(id=inactive_node_id, credential_digest=bytes(32))
        executors = [
            Executor(
                id=executor_id,
                node=active_node,
                backend_kind=backend_kind,
                worker_version="admin-test/1",
                backend_version=f"{backend_kind}-test-v1",
                configuration_fingerprint=f"{backend_kind}-test-v1",
                measured_rate=1_000,
                registered_at=now,
                last_seen_at=now,
            )
            for executor_id, backend_kind in zip(
                active_executor_ids, ("cpu", "cuda"), strict=True
            )
        ]
        database.session.add(
            Executor(
                id=uuid.uuid4(),
                node=inactive_node,
                backend_kind="cpu",
                worker_version="admin-test/1",
                backend_version="cpu-test-v1",
                configuration_fingerprint="cpu-test-v1",
                measured_rate=1_000,
                registered_at=now,
                last_seen_at=now,
            )
        )
        work_unit = WorkUnit(
            campaign=campaign,
            first_group=campaign.first_group,
            end_group=campaign.first_group + 1,
            candidate_count=1,
            generator_version=1,
        )
        database.session.add(
            Assignment(
                work_unit=work_unit,
                executor=executors[0],
                state="leased",
                purpose="primary",
                backend_kind="cpu",
                worker_version="admin-test/1",
                backend_version="cpu-test-v1",
                configuration_fingerprint="cpu-test-v1",
                configuration_generation=0,
                leased_at=now,
                lease_expires_at=now + dt.timedelta(minutes=10),
                last_heartbeat_at=now,
            )
        )
        database.session.commit()

    listing = runner.invoke(args=["node-list"])
    assert listing.exit_code == 0, listing.output
    assert str(active_node_id) in listing.output
    assert str(inactive_node_id) not in listing.output
    assert (
        "executors\ttrusted_executors\tactive_executors\t"
        "active_trusted_executors" in listing.output
    )
    assert "\t2\t0\t1\t0\t" in listing.output

    campaign_executors = runner.invoke(args=["executor-list", "--all"])
    assert campaign_executors.exit_code == 0, campaign_executors.output
    assert str(active_executor_ids[0]) in campaign_executors.output
    assert str(active_executor_ids[1]) not in campaign_executors.output
    assert str(inactive_node_id) not in campaign_executors.output

    all_executors = runner.invoke(args=["executor-list", "--all", "--all-campaigns"])
    assert all_executors.exit_code == 0, all_executors.output
    assert str(active_executor_ids[1]) in all_executors.output
    assert str(inactive_node_id) in all_executors.output

    trusted = runner.invoke(args=["node-trust", str(active_node_id)])
    assert trusted.exit_code == 0, trusted.output
    assert "trusted 2 executor(s)" in trusted.output
    repeated = runner.invoke(args=["node-trust", str(active_node_id)])
    assert repeated.exit_code == 0, repeated.output
    assert "2 already trusted" in repeated.output

    listing = runner.invoke(args=["node-list", "--campaign", "active-node-list"])
    assert "\t2\t2\t1\t1\t" in listing.output

    untrusted = runner.invoke(args=["node-untrust", str(active_node_id)])
    assert untrusted.exit_code == 0, untrusted.output
    assert "untrusted 2 executor(s)" in untrusted.output

    with postgres_app.app_context():
        event_types = list(
            database.session.scalars(
                select(AdministrativeEvent.event_type).where(
                    AdministrativeEvent.target_id.in_(active_executor_ids)
                )
            )
        )
        assert event_types.count("executor_trusted") == 2
        assert event_types.count("executor_untrusted") == 2


def test_public_node_profile_moderation_preserves_owner_input_and_is_audited(
    postgres_app,
) -> None:
    """Name overrides are retry-safe, audited and preserve owner input."""

    node_id = uuid.uuid4()
    with postgres_app.app_context():
        database.session.add(
            Node(
                id=node_id,
                credential_digest=bytes(32),
                public_name="Owner's GPU",
                public_description="Owner-supplied description",
            )
        )
        database.session.commit()

    runner = postgres_app.test_cli_runner()
    invalid = runner.invoke(
        args=["node-profile-name-set", str(node_id), "unsafe\u202ename"]
    )
    assert invalid.exit_code == 2
    assert "must not contain Unicode control characters" in invalid.output

    named = runner.invoke(args=["node-profile-name-set", str(node_id), "Project CUDA"])
    assert named.exit_code == 0, named.output
    assert f"set administrator name override for {node_id}" in named.output
    repeated_name = runner.invoke(
        args=["node-profile-name-set", str(node_id), "Project CUDA"]
    )
    assert repeated_name.exit_code == 0, repeated_name.output
    assert "already set" in repeated_name.output

    cleared = runner.invoke(args=["node-profile-name-clear", str(node_id)])
    assert cleared.exit_code == 0, cleared.output
    repeated_clear = runner.invoke(args=["node-profile-name-clear", str(node_id)])
    assert repeated_clear.exit_code == 0, repeated_clear.output
    assert "already clear" in repeated_clear.output

    with postgres_app.app_context():
        node = database.session.get(Node, node_id)
        assert node is not None
        assert node.public_name == "Owner's GPU"
        assert node.public_description == "Owner-supplied description"
        assert node.administrator_name_override is None
        events = list(
            database.session.scalars(
                select(AdministrativeEvent)
                .where(AdministrativeEvent.target_id == node_id)
                .order_by(AdministrativeEvent.created_at, AdministrativeEvent.id)
            )
        )
        assert [event.event_type for event in events] == [
            "node_public_profile_moderated",
            "node_public_profile_moderated",
        ]
        assert [json.loads(event.detail) for event in events] == [
            {
                "action": "name_override_set",
                "new_name": "Project CUDA",
                "previous_name": None,
            },
            {
                "action": "name_override_cleared",
                "new_name": None,
                "previous_name": "Project CUDA",
            },
        ]


def test_backend_results_can_be_identified_and_flagged_for_trusted_rework(
    postgres_app,
) -> None:
    """A backend defect quarantines only its immutable assignment snapshots."""

    now = dt.datetime(2026, 12, 13, tzinfo=dt.UTC)
    fingerprint = "experimental-2-configuration-class"
    with postgres_app.app_context():
        campaign = Campaign(
            slug="backend-rework",
            display_name="Backend rework test",
            kind="test",
            target=b"\xff" * 8,
            first_group=0,
            end_group=2,
            current_group=2,
            requested_work_seconds=1,
            state="paused",
            validated_candidates=20,
        )
        suspect_node = Node(id=uuid.uuid4(), credential_digest=b"s" * 32)
        independent_node = Node(id=uuid.uuid4(), credential_digest=b"i" * 32)
        suspect_executor = Executor(
            id=uuid.uuid4(),
            node=suspect_node,
            backend_kind="experimental-2",
            worker_version="test-worker/1",
            backend_version="experimental-2-bitslice-v1",
            configuration_fingerprint=fingerprint,
            configuration_generation=3,
            measured_rate=1,
        )
        independent_executor = Executor(
            id=uuid.uuid4(),
            node=independent_node,
            backend_kind="cpu",
            worker_version="test-worker/1",
            backend_version="cpu-test-v1",
            configuration_fingerprint="cpu-test-class",
            configuration_generation=0,
            measured_rate=1,
        )
        first_work = WorkUnit(
            campaign=campaign,
            first_group=0,
            end_group=1,
            candidate_count=10,
            generator_version=1,
            validated_at=now,
            validation_state="validated",
        )
        second_work = WorkUnit(
            campaign=campaign,
            first_group=1,
            end_group=2,
            candidate_count=10,
            generator_version=1,
            validated_at=now,
            validation_state="validated",
        )

        def accepted_result(work_unit: WorkUnit, executor: Executor) -> None:
            assignment = Assignment(
                work_unit=work_unit,
                executor=executor,
                state="completed",
                purpose="primary",
                backend_kind=executor.backend_kind,
                worker_version=executor.worker_version,
                backend_version=executor.backend_version,
                configuration_fingerprint=executor.configuration_fingerprint,
                configuration_generation=executor.configuration_generation,
                leased_at=now,
                lease_expires_at=now + dt.timedelta(minutes=15),
                last_heartbeat_at=now,
                completed_at=now,
            )
            database.session.add(
                CompletionResult(
                    assignment=assignment,
                    outcome="not_found",
                    candidates_tested=work_unit.candidate_count,
                    elapsed_ms=1,
                    accepted=True,
                    validated_at=now,
                    received_at=now,
                )
            )

        accepted_result(first_work, suspect_executor)
        accepted_result(second_work, suspect_executor)
        accepted_result(second_work, independent_executor)
        database.session.add_all(
            [campaign, suspect_node, independent_node, first_work, second_work]
        )
        database.session.commit()

    runner = postgres_app.test_cli_runner()
    listing = runner.invoke(
        args=[
            "assignment-result-list",
            "--campaign",
            "backend-rework",
            "--backend",
            "experimental-2",
            "--fingerprint",
            fingerprint,
            "--accepted-only",
        ]
    )
    assert listing.exit_code == 0, listing.output
    assert listing.output.count("experimental-2-bitslice-v1") == 2

    unconfirmed = runner.invoke(
        args=[
            "backend-results-rework",
            "--campaign",
            "backend-rework",
            "--backend",
            "experimental-2",
            "--fingerprint",
            fingerprint,
        ]
    )
    assert unconfirmed.exit_code == 1
    assert "repeat with --confirm" in unconfirmed.output

    rework = runner.invoke(
        args=[
            "backend-results-rework",
            "--campaign",
            "backend-rework",
            "--backend",
            "experimental-2",
            "--fingerprint",
            fingerprint,
            "--confirm",
        ]
    )
    assert rework.exit_code == 0, rework.output
    assert "quarantined 2 result(s)" in rework.output
    assert "1 work unit(s) require trusted rework" in rework.output
    assert "1 retain independent accepted evidence" in rework.output

    repeated = runner.invoke(
        args=[
            "backend-results-rework",
            "--campaign",
            "backend-rework",
            "--backend",
            "experimental-2",
            "--fingerprint",
            fingerprint,
            "--confirm",
        ]
    )
    assert repeated.exit_code == 0, repeated.output
    assert "no accepted results match" in repeated.output

    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "backend-rework")
        )
        assert campaign is not None
        assert campaign.validated_candidates == 10
        work_units = list(
            database.session.scalars(
                select(WorkUnit)
                .where(WorkUnit.campaign_id == campaign.id)
                .order_by(WorkUnit.first_group)
            )
        )
        assert work_units[0].validation_state == "disputed"
        assert work_units[0].validated_at is None
        assert work_units[1].validation_state == "validated"
        assert work_units[1].validated_at == now
        assert (
            database.session.scalar(
                select(func.count(ValidationEvent.id)).where(
                    ValidationEvent.event_type == "administrative_rework"
                )
            )
            == 2
        )
        event = database.session.scalar(
            select(AdministrativeEvent).where(
                AdministrativeEvent.event_type == "backend_results_rework_requested"
            )
        )
        assert event is not None
        assert json.loads(event.detail)["quarantined_results"] == 2
        assert (
            database.session.scalar(
                select(func.count(AdministrativeEvent.id)).where(
                    AdministrativeEvent.event_type == "backend_results_rework_requested"
                )
            )
            == 1
        )
