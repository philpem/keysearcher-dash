"""Authenticated Prometheus telemetry for the production control plane.

The endpoint reuses the dashboard's campaign snapshot, then encodes aggregate
progress and bounded per-node activity in the Prometheus text exposition format.
Only nodes holding current leases are labelled. Candidate material, worker
credentials, executor identifiers and private diagnostic attributes never enter
the snapshot or output.
"""

import datetime as dt
import hmac
from dataclasses import dataclass

from flask import Blueprint, Response, abort, current_app, request
from flask.typing import ResponseReturnValue

from keysearcher_dash.authorization import bearer_credential
from keysearcher_dash.database import database
from keysearcher_dash.telemetry import (
    ActiveExecutor,
    campaign_overview,
    current_campaign,
)
from keysearcher_dash.work_sizing import effective_executor_rate

metrics_blueprint = Blueprint("metrics", __name__)
_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _escape_label(value: object) -> str:
    """Escape one Prometheus label value according to the text format."""

    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _label_set(**labels: object) -> str:
    """Encode a deterministic label set for one metric sample."""

    encoded = ",".join(
        f'{name}="{_escape_label(value)}"' for name, value in sorted(labels.items())
    )
    return "{" + encoded + "}"


class PrometheusDocument:
    """Build a small, explicit Prometheus 0.0.4 text response."""

    def __init__(self) -> None:
        self._lines: list[str] = []

    def gauge(self, name: str, help_text: str) -> None:
        """Declare one gauge family before its samples are appended."""

        self._lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} gauge"))

    def sample(self, name: str, value: int | float, **labels: object) -> None:
        """Append one numeric sample with optional labels."""

        suffix = _label_set(**labels) if labels else ""
        self._lines.append(f"{name}{suffix} {value}")

    def render(self) -> str:
        """Return a newline-terminated exposition document."""

        return "\n".join(self._lines) + "\n"


@dataclass
class ActiveNodeMetrics:
    """Bounded aggregate of active executors owned by one node."""

    public_name: str
    active_executors: int = 0
    trusted_active_executors: int = 0
    effective_rate: int = 0
    last_seen_at: dt.datetime | None = None


def _active_node_metrics(
    executors: tuple[ActiveExecutor, ...], maximum_effective_rate: int
) -> dict[str, ActiveNodeMetrics]:
    """Group the current executor snapshot by node for labelled samples."""

    nodes: dict[str, ActiveNodeMetrics] = {}
    for executor in executors:
        node_id = str(executor.node_id)
        metrics = nodes.setdefault(
            node_id,
            ActiveNodeMetrics(public_name=executor.node_public_name or ""),
        )
        metrics.active_executors += 1
        metrics.trusted_active_executors += int(executor.trusted)
        if executor.measured_rate is not None:
            metrics.effective_rate += effective_executor_rate(
                executor.measured_rate,
                maximum_effective_rate,
            )
        if metrics.last_seen_at is None or executor.last_seen_at > metrics.last_seen_at:
            metrics.last_seen_at = executor.last_seen_at
    return nodes


def _unix_timestamp(value: dt.datetime) -> float:
    """Convert database timestamps to Unix time, treating naive values as UTC."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.UTC)
    return value.timestamp()


def _metrics_document() -> PrometheusDocument:
    """Build one scrape from the selected campaign and active-lease snapshot."""

    document = PrometheusDocument()
    document.gauge(
        "keysearcher_campaign_present",
        "Whether a campaign is available for control-plane telemetry.",
    )
    campaign = current_campaign(database.session)
    if campaign is None:
        document.sample("keysearcher_campaign_present", 0)
        return document

    maximum_effective_rate = current_app.config["MAX_EFFECTIVE_EXECUTOR_RATE"]
    overview = campaign_overview(
        database.session,
        campaign,
        current_app.config["TIME_PROVIDER"](),
        maximum_effective_rate,
    )
    campaign_labels = {
        "campaign_id": str(campaign.id),
        "kind": campaign.kind,
        "slug": campaign.slug,
        "state": campaign.state,
    }
    stable_campaign_labels = {
        "campaign_id": str(campaign.id),
        "kind": campaign.kind,
        "slug": campaign.slug,
    }
    document.sample("keysearcher_campaign_present", 1)
    document.gauge("keysearcher_campaign_info", "Current campaign identity and state.")
    document.sample("keysearcher_campaign_info", 1, **campaign_labels)

    aggregate_samples = (
        (
            "keysearcher_campaign_total_candidates",
            "Total candidates in the current campaign range.",
            overview.total_candidates,
        ),
        (
            "keysearcher_campaign_allocated_candidates",
            "Candidates allocated by the scheduler.",
            campaign.allocated_candidates,
        ),
        (
            "keysearcher_campaign_validated_candidates",
            "Candidates covered by accepted results.",
            campaign.validated_candidates,
        ),
        (
            "keysearcher_campaign_progress_ratio",
            "Fraction of campaign candidates covered by accepted results.",
            campaign.validated_candidates / overview.total_candidates,
        ),
        (
            "keysearcher_active_executors",
            "Distinct executors holding an unexpired campaign lease.",
            overview.active_search.executor_count,
        ),
        (
            "keysearcher_current_rate_candidates_per_second",
            "Effective rate of executors holding an unexpired campaign lease.",
            overview.active_search.estimated_candidates_per_second,
        ),
        (
            "keysearcher_peak_active_executors",
            "Highest active executor count recorded for the campaign.",
            campaign.peak_active_workers,
        ),
        (
            "keysearcher_peak_rate_candidates_per_second",
            "Highest effective search rate recorded for the campaign.",
            campaign.peak_search_rate,
        ),
    )
    for name, help_text, value in aggregate_samples:
        document.gauge(name, help_text)
        document.sample(name, value, **stable_campaign_labels)

    active_nodes = _active_node_metrics(
        overview.active_executors,
        maximum_effective_rate,
    )
    document.gauge(
        "keysearcher_active_nodes",
        "Distinct nodes with an executor holding an unexpired campaign lease.",
    )
    document.sample(
        "keysearcher_active_nodes", len(active_nodes), **stable_campaign_labels
    )

    node_families = (
        (
            "keysearcher_node_active_executors",
            "Active executors on the node.",
        ),
        (
            "keysearcher_node_trusted_active_executors",
            "Active executors trusted for primary assignment on the node.",
        ),
        (
            "keysearcher_node_rate_candidates_per_second",
            "Effective search rate of active executors on the node.",
        ),
        (
            "keysearcher_node_last_seen_timestamp_seconds",
            "Most recent active executor heartbeat on the node as Unix time.",
        ),
    )
    for name, help_text in node_families:
        document.gauge(name, help_text)

    for node_id, node in sorted(active_nodes.items()):
        labels = {
            **stable_campaign_labels,
            "node_id": node_id,
            "public_name": node.public_name,
        }
        document.sample(
            "keysearcher_node_active_executors",
            node.active_executors,
            **labels,
        )
        document.sample(
            "keysearcher_node_trusted_active_executors",
            node.trusted_active_executors,
            **labels,
        )
        document.sample(
            "keysearcher_node_rate_candidates_per_second",
            node.effective_rate,
            **labels,
        )
        if node.last_seen_at is not None:
            document.sample(
                "keysearcher_node_last_seen_timestamp_seconds",
                _unix_timestamp(node.last_seen_at),
                **labels,
            )
    return document


@metrics_blueprint.get("/metrics")
def prometheus_metrics() -> ResponseReturnValue:
    """Return authenticated telemetry, or conceal the disabled endpoint."""

    expected_token = current_app.config["METRICS_BEARER_TOKEN"]
    if expected_token is None:
        abort(404)

    supplied_token = bearer_credential(request.headers.get("Authorization", ""))
    if supplied_token is None or not hmac.compare_digest(
        supplied_token, expected_token
    ):
        return Response(status=401, headers={"WWW-Authenticate": "Bearer"})

    return Response(_metrics_document().render(), content_type=_CONTENT_TYPE)
