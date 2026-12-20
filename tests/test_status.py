"""Disclosure, aggregation and rendering tests for the public dashboard."""

import datetime as dt
import hashlib
import uuid

import pytest
from sqlalchemy import event, select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Base,
    Campaign,
    CandidateReport,
    CompletionResult,
    Executor,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier
from keysearcher_dash.status import (
    _format_percent,
    _human_count,
    _human_duration,
    _human_rate,
    _megahash_rate,
    _redacted_node_id,
    _si_hash_count,
)

NOW = dt.datetime(2026, 12, 14, 12, tzinfo=dt.UTC)


def _now() -> dt.datetime:
    """Return the fixed dashboard-test clock value."""

    return NOW


@pytest.fixture
def status_app(app):
    """Create the complete schema for fast, isolated dashboard query tests."""

    app.config["TIME_PROVIDER"] = _now
    state = app.extensions["keysearcher_database"]
    Base.metadata.create_all(state.engine)
    yield app
    state.sessions.remove()


@pytest.fixture
def status_client(status_app):
    return status_app.test_client()


def _campaign(
    *,
    slug: str = "dashboard-test",
    kind: str = "recovery",
    state: str = "active",
    publicly_visible: bool = True,
    validated_candidates: int = 0,
    peak_search_rate: int = 0,
) -> Campaign:
    campaign = Campaign(
        slug=slug,
        display_name="CMD05 recovery",
        kind=kind,
        target=bytes.fromhex("a0860c284e94b9b6"),
        first_group=0,
        end_group=100,
        current_group=0,
        requested_work_seconds=900,
        state=state,
        publicly_visible=publicly_visible,
        validated_candidates=validated_candidates,
        peak_active_workers=7,
        peak_search_rate=peak_search_rate,
    )
    database.session.add(campaign)
    database.session.flush()
    return campaign


def _executor(
    *,
    backend_kind: str,
    measured_rate: int | None,
    public_name: str | None = None,
    node_id: uuid.UUID | None = None,
    node: Node | None = None,
    trusted: bool = False,
    hardware_model: str | None = None,
    public_description: str | None = None,
    worker_version: str = "dashboard-test/1",
) -> Executor:
    if node is None:
        node = Node(
            id=node_id or uuid.uuid4(),
            credential_digest=bytes(32),
            public_name=public_name,
            public_description=public_description,
            registered_at=NOW,
        )
    executor = Executor(
        id=uuid.uuid4(),
        node=node,
        backend_kind=backend_kind,
        worker_version=worker_version,
        backend_version=f"{backend_kind}-private-build",
        configuration_fingerprint=f"{backend_kind}-private-configuration",
        hardware_model=hardware_model,
        measured_rate=measured_rate,
        trusted=trusted,
        registered_at=NOW,
        last_seen_at=NOW,
    )
    database.session.add(executor)
    database.session.flush()
    return executor


def _assignment(
    campaign: Campaign,
    executor: Executor,
    interval: int,
    *,
    state: str = "leased",
    lease_expires_at: dt.datetime | None = None,
) -> Assignment:
    work_unit = WorkUnit(
        campaign=campaign,
        first_group=interval,
        end_group=interval + 1,
        candidate_count=1_234_567,
        generator_version=1,
    )
    assignment = Assignment(
        work_unit=work_unit,
        executor=executor,
        state=state,
        purpose="primary",
        backend_kind=executor.backend_kind,
        worker_version=executor.worker_version,
        backend_version=executor.backend_version,
        configuration_fingerprint=executor.configuration_fingerprint,
        configuration_generation=executor.configuration_generation,
        leased_at=NOW - dt.timedelta(minutes=1),
        lease_expires_at=lease_expires_at or NOW + dt.timedelta(minutes=14),
        last_heartbeat_at=NOW,
        completed_at=NOW if state == "completed" else None,
    )
    database.session.add(assignment)
    database.session.flush()
    return assignment


def test_public_node_id_discloses_only_stable_prefix_and_suffix() -> None:
    node_id = uuid.UUID("12345678-1234-4567-89ab-123456789abc")
    assert _redacted_node_id(node_id) == "12345678…9abc"


def test_public_number_formatters_are_compact_but_do_not_own_exact_display() -> None:
    assert _human_count(72_057_594_037_927_936) == "72.1 quadrillion"
    assert _format_percent(0) == "0.00"
    assert _format_percent(0.000000001) == "<0.00000001"
    assert _format_percent(26.0237) == "26.02"
    assert _format_percent(0.012345) == "0.0123"
    assert _format_percent(0.00000168) == "0.00000168"
    assert _human_duration(2_017_000_000) == "63.9 years"
    assert _human_duration(201_700_000) == "6.39 years"
    assert _human_duration(129_600) == "1.5 days"
    assert _human_duration(59) == "less than a minute"
    assert _human_rate(875) == "875 candidates/s"
    assert _human_rate(850_000) == "850 thousand candidates/s"
    assert _human_rate(35_730_092) == "35.7 million candidates/s"
    assert _megahash_rate(35_730_092) == "35.73 MH/s"
    assert _si_hash_count(875) == "875 H"
    assert _si_hash_count(1_210) == "1.21 kH"
    assert _si_hash_count(12_100_000) == "12.1 MH"
    assert _si_hash_count(1_210_000_000) == "1.21 GH"


def test_no_campaign_and_empty_campaign_are_complete_pages(
    status_app, status_client
) -> None:
    home = status_client.get("/")
    assert home.status_code == 200
    assert "<title>Home — BSB ACM key recovery</title>" in home.text
    assert "Help keep BSB receivers alive" in home.text
    assert "A 3V battery is all that stands between history" in home.text
    assert "HackTV can generate D-MAC signals" in home.text
    assert "most of its channels closed soon afterwards" in home.text
    assert "difficult to extract and specific to the receiver" in home.text
    assert "Eurocypher password check" in home.text
    assert "A public, privacy-conscious view" not in home.text
    assert "style-src 'self'" in home.headers["Content-Security-Policy"]
    assert "script-src 'self'" in home.headers["Content-Security-Policy"]
    assert "connect-src 'self'" in home.headers["Content-Security-Policy"]
    assert "form-action 'self'" in home.headers["Content-Security-Policy"]
    bootstrap = status_client.get("/static/vendor/bootstrap/bootstrap.min.css")
    assert bootstrap.status_code == 200
    assert b"Bootstrap  v5.3.9" in bootstrap.data
    assert bootstrap.headers["Cache-Control"] == "public, max-age=3600"
    bootstrap_version = hashlib.sha256(bootstrap.data).hexdigest()[:16]
    assert (
        f'href="/static/vendor/bootstrap/bootstrap.min.css?v={bootstrap_version}"'
    ) in home.text
    versioned_bootstrap = status_client.get(
        f"/static/vendor/bootstrap/bootstrap.min.css?v={bootstrap_version}"
    )
    assert versioned_bootstrap.headers["Cache-Control"] == (
        "public, max-age=31536000, immutable"
    )
    stale_bootstrap = status_client.get(
        "/static/vendor/bootstrap/bootstrap.min.css?v=stale"
    )
    assert stale_bootstrap.headers["Cache-Control"] == "public, max-age=3600"
    site_stylesheet = status_client.get("/static/site.css")
    assert site_stylesheet.status_code == 200
    assert site_stylesheet.headers["Cache-Control"] == "public, max-age=3600"
    site_version = hashlib.sha256(site_stylesheet.data).hexdigest()[:16]
    assert f'href="/static/site.css?v={site_version}"' in home.text
    assert home.headers["Cache-Control"] == "no-store"

    join = status_client.get("/join")
    assert "<title>Join — BSB ACM key recovery</title>" in join.text
    assert "Run the client" in join.text
    assert "Run the worker" not in join.text
    assert "chmod +x keysearcher-multigpu-x86_64.AppImage" in join.text
    assert "./keysearcher-multigpu-x86_64.AppImage" in join.text
    assert r".\keysearcher-windows-x86_64.exe" in join.text
    assert "./keysearcher_worker</code>" in join.text
    assert "--cpu-threads 4</code>" in join.text
    assert "--cpu-priority normal</code>" in join.text
    assert "--no-cpu</code>" in join.text
    assert "--no-gpus</code>" in join.text
    assert "--state-dir /path/to/directory</code>" in join.text
    assert "--gpu-duty-cycle 50</code>" in join.text
    assert "configured FPGA must initialise successfully" in join.text
    assert "nVidia" not in join.text
    assert "Intel and AMD GPU users" in join.text
    assert 'href="https://github.com/philpem/keysearcher/issues/69"' in join.text
    assert 'href="https://github.com/philpem/keysearcher/issues/73"' in join.text
    assert "--backend cuda" not in join.text
    assert "install -d" not in join.text
    assert "mkdir -m 700" not in join.text
    assert "Test one small part of a very large search" not in join.text
    assert "recovered Eurocypher check" not in join.text

    faq = status_client.get("/faq")
    assert faq.status_code == 200
    assert "<title>FAQ — BSB ACM key recovery</title>" in faq.text
    assert "Why do the receivers need restoring?" in faq.text
    assert "direct-to-home satellite reception followed on 29 April" in faq.text
    assert "CMD05 provisioning command" in faq.text
    assert "Decrypt(data=P || 0x00, key=P) == Constant" in faq.text
    assert "about 72 quadrillion" in faq.text
    assert "How long will the search take?" in faq.text
    assert "My NVIDIA GeForce RTX 4060" in faq.text
    assert "except that it isn't there" in faq.text
    assert 'data-candidate-count="72057594037927936"' in faq.text
    assert 'data-reference-rate="35730092"' in faq.text
    assert "1 RTX 4060" in faq.text
    assert "RTX 3060, RTX 4060, RTX 4090 and RTX 5090" in faq.text
    assert "RTX 3060*" in faq.text
    assert "RTX 4090*" in faq.text
    assert "RTX 5090*" in faq.text
    assert "Hover for more information." in faq.text
    assert "*: estimated performance based on RTX4060 measurements." in faq.text
    assert "63.9 years" in faq.text
    assert "6.39 years" in faq.text
    assert "233 days" in faq.text
    assert "560,200 RTX 4060-equivalent GPU-hours" in faq.text
    assert "lowest listed Linux on-demand price" in faq.text
    assert "about $451,000" in faq.text
    assert "about $57,000" in faq.text
    assert "a thousand equally fast GPUs" in faq.text
    assert "scale comparison, not a quotation" in faq.text
    assert "I have not yet benchmarked this search" in faq.text
    assert "claim remains unverified and unproven" in faq.text
    assert "direct connection to an Arduino" in faq.text
    assert "private state directory or one you specify" in faq.text
    assert "transformation called CMD05" not in faq.text
    assert 'aria-current="page"' in faq.text
    duration_script = status_client.get("/static/duration.js")
    assert duration_script.status_code == 200
    assert 'name: "RTX 3060*"' in duration_script.text
    assert 'name: "RTX 4060"' in duration_script.text
    assert 'name: "RTX 4090*"' in duration_script.text
    assert 'name: "RTX 5090*"' in duration_script.text
    duration_script_version = hashlib.sha256(duration_script.data).hexdigest()[:16]
    assert f'src="/static/duration.js?v={duration_script_version}"' in faq.text

    no_campaign = status_client.get("/stats")
    assert no_campaign.status_code == 200
    assert "No campaign configured" in no_campaign.text
    assert "GPU count and worst-case search time" not in no_campaign.text
    assert "duration.js" not in no_campaign.text
    stats_script = status_client.get("/static/stats.js")
    assert stats_script.status_code == 200
    stats_script_version = hashlib.sha256(stats_script.data).hexdigest()[:16]
    assert f'src="/static/stats.js?v={stats_script_version}"' in no_campaign.text
    live_stats = status_client.get("/api/stats")
    assert live_stats.status_code == 200
    assert 'id="live-stats"' in live_stats.text
    assert "<!doctype html>" not in live_stats.text
    assert live_stats.headers["Cache-Control"] == "no-store"
    assert join.status_code == 200

    with status_app.app_context():
        _campaign(state="draft")
        database.session.commit()

    empty_campaign = status_client.get("/stats")
    assert empty_campaign.status_code == 200
    assert "0 of" in empty_campaign.text
    assert "No active search work" in empty_campaign.text
    assert "Not started" in empty_campaign.text
    assert "The campaign has not been activated." in empty_campaign.text
    assert "No verified candidate" in empty_campaign.text
    assert "The search continues." in empty_campaign.text
    assert "No accepted contributions yet" in empty_campaign.text


def test_public_pages_exclude_private_campaigns(status_app, status_client) -> None:
    with status_app.app_context():
        _campaign(publicly_visible=False)
        database.session.commit()

    response = status_client.get("/stats")
    assert response.status_code == 200
    assert "No campaign configured" in response.text
    assert "CMD05 recovery" not in response.text

    live_response = status_client.get("/api/stats")
    assert live_response.status_code == 200
    assert "No campaign configured" in live_response.text
    assert "CMD05 recovery" not in live_response.text


def test_test_preview_requires_body_password_then_uses_revocable_session(
    status_app, status_client
) -> None:
    password = "correct horse battery staple"  # noqa: S105 - test fixture
    status_app.config["TEST_PASSWORD"] = password
    with status_app.app_context():
        _campaign(kind="test", publicly_visible=False)
        database.session.commit()

    login = status_client.get("/stats?test=true")
    assert login.status_code == 200
    assert "View the test campaign" in login.text
    assert "CMD05 recovery" not in login.text
    live_login = status_client.get("/api/stats?test=true")
    assert "View the test campaign" in live_login.text
    assert 'id="live-stats"' not in live_login.text

    rejected = status_client.post(
        "/test-access",
        data={"password": "wrong", "return_endpoint": "status.campaign_stats"},
    )
    assert rejected.status_code == 401
    assert "not accepted" in rejected.text
    assert "wrong" not in rejected.text

    accepted = status_client.post(
        "/test-access",
        data={
            "password": password,
            "return_endpoint": "status.campaign_stats",
        },
    )
    assert accepted.status_code == 303
    assert accepted.headers["Location"] == "/stats?test=true"
    assert password not in accepted.headers["Set-Cookie"]

    preview = status_client.get("/stats?test=true")
    assert preview.status_code == 200
    assert "Private test campaign preview" in preview.text
    assert "Campaign: <code>dashboard-test</code>" in preview.text
    assert "0 of" in preview.text
    assert "No campaign configured" not in preview.text
    assert 'href="/?test=true"' in preview.text
    assert 'href="/faq?test=true"' in preview.text
    live_preview = status_client.get("/api/stats?test=true")
    assert live_preview.status_code == 200
    assert 'id="live-stats"' in live_preview.text
    assert "Private test campaign preview" not in live_preview.text

    status_app.config["TEST_PASSWORD"] = "replacement password"  # noqa: S105
    rotated = status_client.get("/stats?test=true")
    assert "View the test campaign" in rotated.text
    assert "0 of" not in rotated.text


def test_test_preview_is_concealed_when_disabled(status_client) -> None:
    response = status_client.get("/stats?test=true")
    assert response.status_code == 404


def test_test_access_rejects_unapproved_return_endpoint(status_app, status_client):
    status_app.config["TEST_PASSWORD"] = "test password"  # noqa: S105
    response = status_client.post(
        "/test-access",
        data={
            "password": "test password",
            "return_endpoint": "metrics.prometheus_metrics",
        },
    )
    assert response.status_code == 400


def test_campaign_publication_commands_are_explicit_and_audited(status_app) -> None:
    with status_app.app_context():
        campaign = _campaign(publicly_visible=False)
        campaign_id = campaign.id
        database.session.commit()

    runner = status_app.test_cli_runner()
    published = runner.invoke(args=["campaign-publish", "dashboard-test"])
    assert published.exit_code == 0
    assert f"published {campaign_id}" in published.output

    repeated = runner.invoke(args=["campaign-publish", "dashboard-test"])
    assert repeated.exit_code == 0
    assert "already public" in repeated.output

    unpublished = runner.invoke(args=["campaign-unpublish", "dashboard-test"])
    assert unpublished.exit_code == 0
    assert f"unpublished {campaign_id}" in unpublished.output

    with status_app.app_context():
        campaign = database.session.get(Campaign, campaign_id)
        assert campaign is not None
        assert campaign.publicly_visible is False
        events = database.session.scalars(select(AdministrativeEvent)).all()
        assert [event.event_type for event in events] == [
            "campaign_published",
            "campaign_unpublished",
        ]


def test_current_rate_uses_each_benchmarked_active_executor_once(
    status_app, status_client
) -> None:
    with status_app.app_context():
        campaign = _campaign(
            validated_candidates=12,
            peak_search_rate=5_000_000,
        )
        cpu = _executor(backend_kind="cpu", measured_rate=1_200)
        cuda = _executor(backend_kind="cuda", measured_rate=2_000_000)
        unbenchmarked = _executor(backend_kind="hip", measured_rate=None)
        expired = _executor(backend_kind="fpga", measured_rate=8_000_000)
        completed = _executor(backend_kind="sycl", measured_rate=9_000_000)
        diagnostic_only = _executor(backend_kind="cuda", measured_rate=10_000_000)

        _assignment(campaign, cpu, 0)
        _assignment(campaign, cpu, 1)  # An anomalous duplicate lease counts once.
        _assignment(campaign, cuda, 2)
        _assignment(campaign, unbenchmarked, 3)
        _assignment(
            campaign,
            expired,
            4,
            lease_expires_at=NOW - dt.timedelta(seconds=1),
        )
        _assignment(campaign, completed, 5, state="completed")
        assert diagnostic_only.measured_rate == 10_000_000
        database.session.commit()
        total = reference_verifier.candidate_count(
            campaign.first_group, campaign.end_group
        )
        remaining_candidates = total - campaign.validated_candidates
        expected_seconds = (remaining_candidates + 2_001_200 - 1) // 2_001_200
        expected_duration = _human_duration(expected_seconds)

    response = status_client.get("/stats")
    assert response.status_code == 200
    assert "2.00 million candidates/s" in response.text
    assert "2,001,200 candidates/s exact" in response.text
    assert "1.20 thousand candidates/s" in response.text
    assert "2,000,000 exact" in response.text
    assert "5.00 million candidates/s" in response.text
    assert expected_duration in response.text
    assert "At the current rate, to search the whole keyspace." in response.text
    assert "GPU count and worst-case search time" not in response.text
    assert "data-duration-estimator" not in response.text
    assert "CPU" in response.text
    assert "CUDA" in response.text
    assert ">FPGA</dt>" not in response.text
    assert "HIP" not in response.text
    assert "SYCL" not in response.text
    assert "<strong>3</strong><span>Most ever: 7</span>" in response.text

    home = status_client.get("/")
    assert f"{100.0 * campaign.validated_candidates / total:.2f}%" in home.text
    assert "2.00 million candidates/s" in home.text
    assert "5.00 million candidates/s" in home.text
    assert expected_duration in home.text
    assert "%.6f" not in home.text


def test_active_unbenchmarked_executor_reports_rate_as_unavailable(
    status_app, status_client
) -> None:
    with status_app.app_context():
        campaign = _campaign()
        executor = _executor(backend_kind="hip", measured_rate=None)
        _assignment(campaign, executor, 0)
        database.session.commit()

    response = status_client.get("/stats")
    assert "Rate unavailable" in response.text
    assert "Active work has no current benchmark estimate" in response.text
    assert "Not currently estimable" in response.text
    assert "A current measured search rate is required." in response.text
    assert "Rate by backend" not in response.text


def test_completed_campaign_reports_audited_wall_clock_duration(
    status_app, status_client
) -> None:
    """Use lifecycle audit evidence rather than mutable campaign timestamps."""

    with status_app.app_context():
        campaign = _campaign(state="completed")
        database.session.add_all(
            [
                AdministrativeEvent(
                    event_type="campaign_activated",
                    target_id=campaign.id,
                    created_at=NOW - dt.timedelta(days=3, hours=12),
                ),
                AdministrativeEvent(
                    event_type="campaign_completed",
                    target_id=campaign.id,
                    created_at=NOW,
                ),
            ]
        )
        database.session.commit()

    stats = status_client.get("/stats")
    assert stats.status_code == 200
    assert "Search completed" in stats.text
    assert "Completed in 3.5 days" in stats.text
    assert "Wall-clock time from campaign activation to completion." in stats.text

    home = status_client.get("/")
    assert home.status_code == 200
    assert "Search completed" in home.text
    assert "Completed in 3.5 days" in home.text


def test_exhausted_keyspace_uses_final_validation_as_completion_time(
    status_app, status_client
) -> None:
    """Recognise exhaustive completion even before an administrative stop."""

    with status_app.app_context():
        campaign = _campaign()
        total_candidates = reference_verifier.candidate_count(
            campaign.first_group, campaign.end_group
        )
        campaign.validated_candidates = total_candidates
        database.session.add_all(
            [
                AdministrativeEvent(
                    event_type="campaign_activated",
                    target_id=campaign.id,
                    created_at=NOW - dt.timedelta(days=1),
                ),
                WorkUnit(
                    campaign=campaign,
                    first_group=campaign.first_group,
                    end_group=campaign.end_group,
                    candidate_count=total_candidates,
                    generator_version=1,
                    validation_state="validated",
                    validated_at=NOW,
                ),
            ]
        )
        database.session.commit()

    response = status_client.get("/stats")
    assert response.status_code == 200
    assert "Completed in 1.0 days" in response.text
    assert "At the current rate, to search the whole keyspace." not in response.text


def test_extension_backend_is_included_in_current_rate(
    status_app, status_client
) -> None:
    """Render a provider branch without requiring a dashboard allow-list update."""

    with status_app.app_context():
        campaign = _campaign()
        executor = _executor(backend_kind="experimental-2", measured_rate=12_345)
        _assignment(campaign, executor, 0)
        database.session.commit()

    response = status_client.get("/stats")
    assert response.status_code == 200
    assert "EXPERIMENTAL-2" in response.text
    assert "12,345 exact" in response.text


def test_current_rate_caps_each_executor_at_effective_policy(
    status_app, status_client
) -> None:
    status_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"] = 1_000_000
    with status_app.app_context():
        campaign = _campaign()
        executor = _executor(backend_kind="cuda", measured_rate=50_000_000)
        _assignment(campaign, executor, 0)
        completed_assignment = _assignment(campaign, executor, 1, state="completed")
        database.session.add(
            CompletionResult(
                assignment=completed_assignment,
                outcome="not_found",
                candidates_tested=completed_assignment.work_unit.candidate_count,
                elapsed_ms=10_000,
                accepted=True,
                validated_at=NOW,
            )
        )
        database.session.commit()

    response = status_client.get("/stats")
    assert response.status_code == 200
    assert "1.00 million candidates/s" in response.text
    assert "50,000,000 candidates/s exact" not in response.text
    assert "1.00 MH/s" in response.text


def test_candidate_and_contributor_rendering_preserves_public_privacy(
    status_app, status_client
) -> None:
    named_node_id = uuid.UUID("11111111-2222-4333-8444-555555555555")
    hidden_node_id = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    private_fingerprint = "cpu-private-configuration"
    withheld_key = bytes.fromhex("00112233445566")
    disclosed_key = bytes.fromhex("10213243546576")

    with status_app.app_context():
        campaign = _campaign()
        contributor = _executor(
            backend_kind="cpu",
            measured_rate=10_000,
            public_name="Project CPU",
            node_id=named_node_id,
            trusted=True,
            hardware_model="AMD Ryzen 9 5950X",
            public_description="A quiet workstation in Cambridge.",
        )
        contributor_gpu = _executor(
            backend_kind="cuda",
            measured_rate=20_000_000,
            node=contributor.node,
            trusted=True,
            hardware_model="NVIDIA GeForce RTX 3060",
            worker_version="dashboard-test/2",
        )
        new_active_gpu = _executor(
            backend_kind="sycl",
            measured_rate=30_000,
            node=contributor.node,
            trusted=True,
            hardware_model="Intel Arc Pro A40",
            worker_version="dashboard-test/2",
        )
        retired_gpu = _executor(
            backend_kind="cuda",
            measured_rate=35_000_000,
            node=contributor.node,
            hardware_model="NVIDIA GeForce RTX 4060",
            worker_version="retired-client/1",
        )
        active_unbenchmarked_fpga = _executor(
            backend_kind="fpga",
            measured_rate=None,
            node=contributor.node,
            trusted=True,
            hardware_model="Test FPGA",
            worker_version="dashboard-test/2",
        )
        anonymous_contributor = _executor(
            backend_kind="cuda",
            measured_rate=20_000,
            node_id=hidden_node_id,
            hardware_model="AMD Radeon RX 7800 XT",
        )
        hidden = _executor(
            backend_kind="fpga",
            measured_rate=30_000,
            public_name="Registered but hidden",
        )
        # The processor list and trust marker are current-state views: the
        # untrusted retired GPU has only completed work, while every executor
        # with a live lease is trusted (including the unbenchmarked FPGA).
        first_assignment = _assignment(campaign, contributor, 0, state="completed")
        gpu_assignment = _assignment(campaign, contributor_gpu, 3, state="completed")
        retired_gpu_assignment = _assignment(
            campaign, retired_gpu, 7, state="completed"
        )
        second_assignment = _assignment(
            campaign, anonymous_contributor, 1, state="completed"
        )
        _assignment(campaign, hidden, 2)
        _assignment(campaign, contributor, 4)
        _assignment(campaign, contributor_gpu, 5)
        _assignment(campaign, new_active_gpu, 6)
        _assignment(campaign, active_unbenchmarked_fpga, 8)
        database.session.add_all(
            [
                CompletionResult(
                    assignment=first_assignment,
                    outcome="candidate_reported",
                    candidates_tested=1_234_567,
                    elapsed_ms=10_000,
                    accepted=True,
                    validated_at=NOW,
                ),
                CompletionResult(
                    assignment=second_assignment,
                    outcome="not_found",
                    candidates_tested=1_234_567,
                    elapsed_ms=10_000,
                    accepted=True,
                    validated_at=NOW,
                ),
                CompletionResult(
                    assignment=gpu_assignment,
                    outcome="not_found",
                    candidates_tested=1_234_567,
                    elapsed_ms=10_000,
                    accepted=True,
                    validated_at=NOW,
                ),
                CompletionResult(
                    assignment=retired_gpu_assignment,
                    outcome="not_found",
                    candidates_tested=1_234_567,
                    elapsed_ms=10_000,
                    accepted=True,
                    validated_at=NOW,
                ),
                CandidateReport(
                    assignment_id=first_assignment.id,
                    candidate_key=withheld_key,
                    fibre_group=0,
                    verification_state="verified",
                    disclosed_at=None,
                    received_at=NOW,
                ),
            ]
        )
        database.session.commit()

    withheld = status_client.get("/stats")
    assert "1 in review" in withheld.text
    assert "Verified by the server, awaiting human review" in withheld.text
    assert withheld_key.hex() not in withheld.text
    assert "Project CPU" in withheld.text
    assert "Client version" in withheld.text
    assert "dashboard-test/1 + dashboard-test/2" in withheld.text
    assert "retired-client/1" not in withheld.text
    assert "20.04 MH/s" in withheld.text
    assert "Real performance can wax and wane" in withheld.text
    assert "AMD Ryzen 9 5950X" in withheld.text
    assert "NVIDIA GeForce RTX 3060" in withheld.text
    assert "Intel Arc Pro A40" in withheld.text
    assert "↳ GPU (CUDA) — NVIDIA GeForce RTX 4060" not in withheld.text
    assert "Test FPGA" in withheld.text
    assert "Rate unavailable" in withheld.text
    assert 'data-sort-key="node"' in withheld.text
    assert 'data-sort-key="client-version"' in withheld.text
    assert 'data-sort-key="candidates"' in withheld.text
    assert 'data-sort-key="assignments"' not in withheld.text
    assert "Accepted assignments" not in withheld.text
    assert "3.70 MH" in withheld.text
    assert 'title="Exactly 3,703,701 candidates tested"' in withheld.text
    assert "exactly 3,703,701 candidates tested" in withheld.text
    assert 'aria-sort="descending"' in withheld.text
    assert 'title="Active processors are trusted to verify results"' in withheld.text
    assert "AMD Radeon RX 7800 XT" not in withheld.text
    assert "0.01 MH/s" in withheld.text
    assert "20.00 MH/s" in withheld.text
    assert "A quiet workstation in Cambridge." in withheld.text
    assert "How much has been searched?" in withheld.text
    assert (
        "Project-controlled processors can authoritatively complete"
        not in withheld.text
    )
    assert "Trusted node" not in withheld.text
    assert "executor trusted by an administrator" not in withheld.text
    assert "aaaaaaaa…eeee" in withheld.text
    assert "Registered but hidden" not in withheld.text
    assert str(named_node_id) not in withheld.text
    assert str(hidden_node_id) not in withheld.text
    assert private_fingerprint not in withheld.text
    assert "cpu-private-build" not in withheld.text
    assert "cuda-private-build" not in withheld.text

    with status_app.app_context():
        named_node = database.session.get(Node, named_node_id)
        assert named_node is not None
        named_node.administrator_name_override = "Moderated contributor"
        database.session.commit()

    moderated = status_client.get("/stats")
    assert "Moderated contributor" in moderated.text
    assert "Project CPU" not in moderated.text
    assert "A quiet workstation in Cambridge." in moderated.text

    with status_app.app_context():
        named_node = database.session.get(Node, named_node_id)
        assert named_node is not None
        named_node.administrator_name_override = None
        database.session.commit()

    restored_profile = status_client.get("/stats")
    assert "Moderated contributor" not in restored_profile.text
    assert "Project CPU" in restored_profile.text
    assert "A quiet workstation in Cambridge." in restored_profile.text

    with status_app.app_context():
        database.session.add(
            CandidateReport(
                assignment_id=first_assignment.id,
                candidate_key=disclosed_key,
                fibre_group=0,
                verification_state="verified",
                disclosed_at=NOW,
                received_at=NOW + dt.timedelta(seconds=1),
            )
        )
        database.session.commit()

    disclosed = status_client.get("/stats")
    assert disclosed_key.hex() in disclosed.text
    assert withheld_key.hex() not in disclosed.text
    assert "1 additional verified candidate is in review" in disclosed.text


def test_dashboard_query_count_is_independent_of_contributor_count(
    status_app, status_client
) -> None:
    with status_app.app_context():
        campaign = _campaign()
        for index in range(8):
            executor = _executor(
                backend_kind="cpu",
                measured_rate=1_000 + index,
                public_name=f"Contributor {index}",
            )
            assignment = _assignment(campaign, executor, index, state="completed")
            _assignment(campaign, executor, index + 8)
            database.session.add(
                CompletionResult(
                    assignment=assignment,
                    outcome="not_found",
                    candidates_tested=1_234_567,
                    elapsed_ms=10_000,
                    accepted=True,
                    validated_at=NOW,
                )
            )
        database.session.commit()

    statements = []

    def record_statement(*_args) -> None:
        statements.append(1)

    engine = status_app.extensions["keysearcher_database"].engine
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        response = status_client.get("/stats")
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert response.status_code == 200
    assert len(statements) == 5
    assert "Contributor 7" in response.text


def test_inactive_contributor_does_not_disclose_a_stale_client_version(
    status_app, status_client
) -> None:
    with status_app.app_context():
        campaign = _campaign()
        executor = _executor(
            backend_kind="cpu",
            measured_rate=1_000,
            public_name="Inactive contributor",
            worker_version="retired-client/1",
        )
        assignment = _assignment(campaign, executor, 0, state="completed")
        database.session.add(
            CompletionResult(
                assignment=assignment,
                outcome="not_found",
                candidates_tested=1_234_567,
                elapsed_ms=10_000,
                accepted=True,
                validated_at=NOW,
            )
        )
        database.session.commit()

    response = status_client.get("/stats")

    assert response.status_code == 200
    assert "Inactive contributor" in response.text
    assert 'data-sort-client-version=""' in response.text
    assert "retired-client/1" not in response.text
    assert response.text.count(">Inactive</span>") == 2
