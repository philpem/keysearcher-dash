"""Structural checks for the importable Grafana campaign dashboard.

Grafana remains the authority on its dashboard model; these tests protect the
project-owned contract around data-source substitution, published metric names
and the deliberate 24-column layout without reproducing Grafana's schema.
"""

import json
import re
from pathlib import Path

_DASHBOARD_PATH = (
    Path(__file__).resolve().parents[1]
    / "observability"
    / "grafana"
    / "keysearcher-dashboard.json"
)
_DASHBOARD_METRICS = {
    "keysearcher_active_executors",
    "keysearcher_active_nodes",
    "keysearcher_campaign_allocated_candidates",
    "keysearcher_campaign_info",
    "keysearcher_campaign_present",
    "keysearcher_campaign_progress_ratio",
    "keysearcher_campaign_total_candidates",
    "keysearcher_campaign_validated_candidates",
    "keysearcher_current_rate_candidates_per_second",
    "keysearcher_node_last_seen_timestamp_seconds",
    "keysearcher_node_rate_candidates_per_second",
    "keysearcher_peak_rate_candidates_per_second",
}


def _dashboard() -> dict[str, object]:
    """Load the checked-in dashboard through the standard JSON decoder."""

    with _DASHBOARD_PATH.open(encoding="utf-8") as dashboard_file:
        return json.load(dashboard_file)


def test_dashboard_uses_import_selected_prometheus_for_every_query() -> None:
    dashboard = _dashboard()
    assert dashboard["__inputs"] == [
        {
            "description": "Prometheus instance scraping the keysearcher control plane",
            "label": "Prometheus",
            "name": "DS_PROMETHEUS",
            "pluginId": "prometheus",
            "pluginName": "Prometheus",
            "type": "datasource",
        }
    ]

    expressions = []
    for panel in dashboard["panels"]:
        assert panel["datasource"] == {
            "type": "prometheus",
            "uid": "${DS_PROMETHEUS}",
        }
        for target in panel["targets"]:
            assert target["datasource"] == panel["datasource"]
            expressions.append(target["expr"])

    referenced_metrics = {
        metric
        for expression in expressions
        for metric in re.findall(r"keysearcher_[a-z_]+", expression)
    }
    assert referenced_metrics == _DASHBOARD_METRICS


def test_dashboard_layout_has_unique_non_overlapping_panels() -> None:
    dashboard = _dashboard()
    panels = dashboard["panels"]
    panel_ids = [panel["id"] for panel in panels]
    assert len(panel_ids) == len(set(panel_ids))

    occupied_cells = set()
    for panel in panels:
        position = panel["gridPos"]
        assert 0 <= position["x"] < 24
        assert 1 <= position["w"] <= 24
        assert position["x"] + position["w"] <= 24
        assert position["y"] >= 0
        assert position["h"] > 0

        panel_cells = {
            (x, y)
            for x in range(position["x"], position["x"] + position["w"])
            for y in range(position["y"], position["y"] + position["h"])
        }
        assert occupied_cells.isdisjoint(panel_cells)
        occupied_cells.update(panel_cells)

    headline_titles = [panel["title"] for panel in panels[:3]]
    assert headline_titles == [
        "Percent complete",
        "Current rate",
        "Highest-ever rate",
    ]
