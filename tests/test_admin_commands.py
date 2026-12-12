"""PostgreSQL integration tests for the SSH administration boundary.

These scenarios use Flask's CLI runner, the same command surface invoked by the
production Compose wrapper. They verify lifecycle guards, retry-safe trust
changes, credential-free inspection output and append-only administrative events.
"""

import datetime as dt
import uuid

from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import AdministrativeEvent, Executor, Node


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
    assert "admin-test\tdraft\ttest" in listing.output
    status = runner.invoke(args=["campaign-status", "admin-test"])
    assert status.exit_code == 0, status.output
    assert "target: d79f844a0369d048" in status.output
    assert "schedule_hash: not-activated" in status.output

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
                measured_rate=1234,
                registered_at=now,
                last_seen_at=now,
            )
        )
        database.session.commit()

    runner = postgres_app.test_cli_runner()
    node_listing = runner.invoke(args=["node-list"])
    assert node_listing.exit_code == 0, node_listing.output
    assert str(node_id) in node_listing.output
    assert "staging CPU [31m" in node_listing.output
    assert "staging\nCPU" not in node_listing.output
    assert credential_digest.hex() not in node_listing.output
    executor_listing = runner.invoke(args=["executor-list", "--node", str(node_id)])
    assert executor_listing.exit_code == 0, executor_listing.output
    assert str(executor_id) in executor_listing.output
    assert "admin-test/1 forged-column" in executor_listing.output
    assert "admin-test/1\tforged-column" not in executor_listing.output
    assert "1234" in executor_listing.output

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
