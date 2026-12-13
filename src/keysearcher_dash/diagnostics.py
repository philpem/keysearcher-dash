"""Server-driven known-answer checks for worker compute backends.

Diagnostics are deliberately separate from campaign work: they gate an executor
configuration without affecting coverage, reputation, candidates or contributor
statistics. The fixed vectors were independently completed by trusted workers in
Campaign A. Their order is randomized for each request, but every configuration
generation must pass both before ordinary work can be leased.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class DiagnosticVector:
    """One bounded search with an authoritative expected result."""

    vector_id: str
    target: bytes
    first_group: int
    end_group: int
    expected_candidate: bytes | None


KNOWN_GROUP = 0x12F684C26
KNOWN_TARGET = bytes.fromhex("d79f844a0369d048")
KNOWN_CANDIDATE = bytes.fromhex("23242526272829")

DIAGNOSTIC_VECTORS = (
    DiagnosticVector(
        vector_id="known-positive-v1",
        target=KNOWN_TARGET,
        first_group=KNOWN_GROUP,
        end_group=KNOWN_GROUP + 1,
        expected_candidate=KNOWN_CANDIDATE,
    ),
    DiagnosticVector(
        vector_id="known-negative-v1",
        target=KNOWN_TARGET,
        first_group=KNOWN_GROUP + 1,
        end_group=KNOWN_GROUP + 2,
        expected_candidate=None,
    ),
)
DIAGNOSTIC_BY_ID = {vector.vector_id: vector for vector in DIAGNOSTIC_VECTORS}
