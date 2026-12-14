"""Structural validation for the authoritative worker protocol document."""

from pathlib import Path

import yaml
from openapi_spec_validator import validate

from keysearcher_dash.backend_kinds import BACKEND_KINDS


def test_worker_v1_is_valid_openapi() -> None:
    specification_path = (
        Path(__file__).resolve().parents[1] / "openapi" / "worker-v1.yaml"
    )
    with specification_path.open(encoding="utf-8") as specification_file:
        specification = yaml.safe_load(specification_file)

    validate(specification)

    schemas = specification["components"]["schemas"]
    expected_kinds = list(BACKEND_KINDS)
    assert (
        schemas["ExecutorRegistration"]["properties"]["backend_kind"]["enum"]
        == expected_kinds
    )
    assert schemas["Executor"]["properties"]["backend_kind"]["enum"] == expected_kinds
    assert schemas["ExecutorRegistration"]["required"] == [
        "backend_kind",
        "worker_version",
    ]
    assert all(
        "429" in operation["responses"]
        for path in specification["paths"].values()
        for operation in path.values()
    )
