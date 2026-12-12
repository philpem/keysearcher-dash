"""Structural validation for the authoritative worker protocol document."""

from pathlib import Path

import yaml
from openapi_spec_validator import validate


def test_worker_v1_is_valid_openapi() -> None:
    specification_path = (
        Path(__file__).resolve().parents[1] / "openapi" / "worker-v1.yaml"
    )
    with specification_path.open(encoding="utf-8") as specification_file:
        specification = yaml.safe_load(specification_file)

    validate(specification)
