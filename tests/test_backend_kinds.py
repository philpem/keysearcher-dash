"""Boundary and presentation tests for provider-owned backend identifiers."""

import pytest

from keysearcher_dash.backend_kinds import (
    backend_kind_public_label,
    ordered_backend_kinds,
    validate_backend_kind,
)


@pytest.mark.parametrize(
    "backend_kind",
    ["cpu", "metal", "experimental-2", "branch_backend"],
)
def test_backend_identifier_accepts_known_and_extension_providers(
    backend_kind: str,
) -> None:
    assert validate_backend_kind(backend_kind) == backend_kind


@pytest.mark.parametrize(
    "backend_kind",
    ["", "Metal", "2metal", "metal!", "provider-name-too-long"],
)
def test_backend_identifier_rejects_unsafe_values(backend_kind: str) -> None:
    with pytest.raises(ValueError, match="lowercase 1 to 16 character identifier"):
        validate_backend_kind(backend_kind)


def test_extension_provider_has_stable_fallback_presentation() -> None:
    assert backend_kind_public_label("metal") == "GPU (Metal)"
    assert backend_kind_public_label("experimental-2") == "EXPERIMENTAL-2"
    assert ordered_backend_kinds(["experimental-2", "cuda", "cpu", "cuda"]) == (
        "cpu",
        "cuda",
        "experimental-2",
    )
