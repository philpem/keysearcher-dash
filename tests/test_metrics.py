"""Authentication, cardinality and disclosure tests for Prometheus telemetry."""

import datetime as dt
import uuid

import pytest
from sqlalchemy import event

from keysearcher_dash.database import database
from keysearcher_dash.models import Assignment, Base, Campaign, Executor, Node, WorkUnit
from keysearcher_dash.reference import reference_verifier

NOW = dt.datetime(2026, 12, 14, 12, tzinfo=dt.UTC)
TOKEN = "metrics-" + "a" * 32


def _now() -> dt.datetime:
    """Return the fixed scrape-test clock value."""

    return NOW


@pytest.fixture
def metrics_app(app):
    """Enable metrics and create the schema for isolated scrape tests."""

    app.config.update(METRICS_BEARER_TOKEN=TOKEN, TIME_PROVIDER=_now)
    state = app.extensions["keysearcher_database"]
    Base.metadata.create_all(state.engine)
    yield app
    state.sessions.remove()


@pytest.fixture
def metrics_client(metrics_app):
    return metrics_app.test_client()


def _campaign() -> Campaign:
    campaign = Campaign(
        slug="metrics-test",
        display_name="Private campaign title",
        kind="recovery",
        target=bytes.fromhex("a0860c284e94b9b6"),
        first_group=0,
        end_group=100,
        current_group=20,
        allocated_candidates=12_000,
        validated_candidates=10_000,
        requested_work_seconds=900,
        state="active",
        peak_active_workers=12,
        peak_search_rate=8_000_000,
    )
    database.session.add(campaign)
    database.session.flush()
    return campaign


def _executor(
    *,
    node_id: uuid.UUID,
    executor_id: uuid.UUID,
    public_name: str | None,
    measured_rate: int | None,
    trusted: bool = False,
) -> Executor:
    node = database.session.get(Node, node_id)
    if node is None:
        node = Node(
            id=node_id,
            credential_digest=bytes.fromhex("55" * 32),
            public_name=public_name,
            registered_at=NOW,
        )
    executor = Executor(
        id=executor_id,
        node=node,
        backend_kind="cpu",
        worker_version="private-worker-version",
        backend_version="private-backend-version",
        configuration_fingerprint="private-configuration-fingerprint",
        measured_rate=measured_rate,
        trusted=trusted,
        registered_at=NOW,
        last_seen_at=NOW - dt.timedelta(seconds=10),
    )
    database.session.add(executor)
    database.session.flush()
    return executor


def _lease(
    campaign: Campaign,
    executor: Executor,
    interval: int,
    *,
    expires_at: dt.datetime,
) -> None:
    work_unit = WorkUnit(
        campaign=campaign,
        first_group=interval,
        end_group=interval + 1,
        candidate_count=1_000,
        generator_version=1,
    )
    database.session.add(
        Assignment(
            work_unit=work_unit,
            executor=executor,
            state="leased",
            purpose="primary",
            backend_kind=executor.backend_kind,
            worker_version=executor.worker_version,
            backend_version=executor.backend_version,
            configuration_fingerprint=executor.configuration_fingerprint,
            configuration_generation=executor.configuration_generation,
            leased_at=NOW - dt.timedelta(minutes=1),
            lease_expires_at=expires_at,
            last_heartbeat_at=NOW,
        )
    )


def test_metrics_endpoint_is_concealed_when_not_configured(client) -> None:
    response = client.get("/metrics")
    assert response.status_code == 404


@pytest.mark.parametrize(
    "authorization",
    [None, "Basic abc", "Bearer", "Bearer wrong-token"],
)
def test_metrics_endpoint_requires_its_dedicated_token(
    metrics_client, authorization: str | None
) -> None:
    headers = {} if authorization is None else {"Authorization": authorization}
    response = metrics_client.get("/metrics", headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert response.data == b""


def test_empty_database_scrape_is_valid(metrics_client) -> None:
    response = metrics_client.get(
        "/metrics", headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert response.status_code == 200
    assert response.mimetype == "text/plain"
    assert "keysearcher_campaign_present 0\n" in response.text


def test_scrape_reports_aggregate_and_only_active_node_metrics(
    metrics_app, metrics_client
) -> None:
    active_node_id = uuid.UUID("11111111-2222-4333-8444-555555555555")
    active_executor_id = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    second_executor_id = uuid.UUID("aaaaaaaa-bbbb-4ccc-8ddd-ffffffffffff")
    expired_node_id = uuid.UUID("99999999-2222-4333-8444-555555555555")
    expired_executor_id = uuid.UUID("bbbbbbbb-bbbb-4ccc-8ddd-eeeeeeeeeeee")
    with metrics_app.app_context():
        campaign = _campaign()
        active = _executor(
            node_id=active_node_id,
            executor_id=active_executor_id,
            public_name='Fast \\ node "one"\nline',
            measured_rate=1_500,
            trusted=True,
        )
        second = _executor(
            node_id=active_node_id,
            executor_id=second_executor_id,
            public_name='Fast \\ node "one"\nline',
            measured_rate=None,
        )
        expired = _executor(
            node_id=expired_node_id,
            executor_id=expired_executor_id,
            public_name="Expired node",
            measured_rate=99_000,
        )
        _lease(campaign, active, 0, expires_at=NOW + dt.timedelta(minutes=10))
        _lease(campaign, active, 1, expires_at=NOW + dt.timedelta(minutes=10))
        _lease(campaign, second, 2, expires_at=NOW + dt.timedelta(minutes=10))
        _lease(campaign, expired, 3, expires_at=NOW - dt.timedelta(seconds=1))
        database.session.commit()
        total_candidates = reference_verifier.candidate_count(0, 100)

    response = metrics_client.get(
        "/metrics", headers={"Authorization": f"bearer {TOKEN}"}
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    campaign_labels = f'campaign_id="{campaign.id}",kind="recovery",slug="metrics-test"'
    assert (
        f"keysearcher_campaign_total_candidates{{{campaign_labels}}} {total_candidates}"
    ) in response.text
    expected_samples = {
        "keysearcher_campaign_allocated_candidates": 12_000,
        "keysearcher_campaign_validated_candidates": 10_000,
        "keysearcher_active_executors": 2,
        "keysearcher_active_nodes": 1,
        "keysearcher_current_rate_candidates_per_second": 1_500,
        "keysearcher_peak_active_executors": 12,
        "keysearcher_peak_rate_candidates_per_second": 8_000_000,
    }
    for metric_name, expected_value in expected_samples.items():
        assert f"{metric_name}{{{campaign_labels}}} {expected_value}" in response.text
    assert (
        f'node_id="{active_node_id}",public_name="Fast \\\\ node '
        '\\"one\\"\\nline",slug="metrics-test"} 2'
    ) in response.text
    assert "keysearcher_node_trusted_active_executors" in response.text
    assert "Expired node" not in response.text
    assert str(expired_node_id) not in response.text

    # Operational telemetry intentionally excludes executor and protocol secrets.
    assert str(active_executor_id) not in response.text
    assert "private-worker-version" not in response.text
    assert "private-backend-version" not in response.text
    assert "private-configuration-fingerprint" not in response.text
    assert "Private campaign title" not in response.text
    assert "a0860c284e94b9b6" not in response.text
    assert "55" * 32 not in response.text


def test_scrape_query_count_is_independent_of_active_node_count(
    metrics_app, metrics_client
) -> None:
    with metrics_app.app_context():
        campaign = _campaign()
        for index in range(8):
            executor = _executor(
                node_id=uuid.uuid4(),
                executor_id=uuid.uuid4(),
                public_name=f"Node {index}",
                measured_rate=1_000 + index,
            )
            _lease(
                campaign,
                executor,
                index,
                expires_at=NOW + dt.timedelta(minutes=10),
            )
        database.session.commit()

    statements = []

    def record_statement(*_args) -> None:
        statements.append(1)

    engine = metrics_app.extensions["keysearcher_database"].engine
    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        response = metrics_client.get(
            "/metrics", headers={"Authorization": f"Bearer {TOKEN}"}
        )
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert response.status_code == 200
    assert len(statements) == 2
    assert 'keysearcher_active_nodes{campaign_id="' in response.text
    assert ',kind="recovery",slug="metrics-test"} 8' in response.text
