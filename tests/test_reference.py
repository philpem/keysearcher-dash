"""Integration tests for the Python-to-native authoritative verifier boundary."""

import pytest

from keysearcher_dash.reference import CANONICAL_GROUP_COUNT, reference_verifier


def test_known_candidate_and_fibre(app) -> None:
    key = bytes.fromhex("23 24 25 26 27 28 29")
    target = bytes.fromhex("D7 9F 84 4A 03 69 D0 48")

    with app.app_context():
        assert reference_verifier.verifies(key, target)
        assert reference_verifier.fibre_group(key) == 0x12F684C26
        assert reference_verifier.fibre_size(0x12F684C26) == 456_533


def test_candidate_prefix_covers_exact_binary_keyspace(app) -> None:
    with app.app_context():
        assert reference_verifier.candidate_prefix(0) == 0
        assert reference_verifier.candidate_prefix(CANONICAL_GROUP_COUNT) == 2**56
        assert (
            reference_verifier.candidate_count(0x12F684BA6, 0x12F684CA6) == 116_338_838
        )


def test_reference_rejects_invalid_python_inputs(app) -> None:
    with app.app_context():
        with pytest.raises(ValueError, match="exactly 7 bytes"):
            reference_verifier.fibre_group(b"short")
        with pytest.raises(ValueError, match="outside the canonical range"):
            reference_verifier.candidate_prefix(CANONICAL_GROUP_COUNT + 1)
        with pytest.raises(ValueError, match="reversed endpoints"):
            reference_verifier.candidate_count(2, 1)
