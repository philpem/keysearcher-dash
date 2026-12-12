"""Unit test for public node identifier redaction."""

import uuid

from keysearcher_dash.status import _redacted_node_id


def test_public_node_id_discloses_only_stable_prefix_and_suffix() -> None:
    node_id = uuid.UUID("12345678-1234-4567-89ab-123456789abc")
    assert _redacted_node_id(node_id) == "12345678…9abc"
