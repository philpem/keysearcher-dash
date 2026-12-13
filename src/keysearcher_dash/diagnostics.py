"""Server-driven known-answer checks for worker compute backends.

Diagnostics are deliberately separate from campaign work: they gate an executor
configuration without affecting coverage, reputation, candidates or contributor
statistics. Active vectors use one-candidate fibres so a backend checks both
outcomes without turning its startup gate into a throughput job. Their order is
randomized for each request, but every configuration generation must pass both
before ordinary work can be leased.

Published vector identifiers are immutable protocol data. Superseded vectors
remain in ``DIAGNOSTIC_BY_ID`` so an in-flight worker can submit its result after
a server deployment, while only ``DIAGNOSTIC_VECTORS`` controls new work gates.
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


LEGACY_DIAGNOSTIC_VECTORS = (
    DiagnosticVector(
        vector_id="known-positive-v1",
        target=bytes.fromhex("d79f844a0369d048"),
        first_group=0x12F684C26,
        end_group=0x12F684C27,
        expected_candidate=bytes.fromhex("23242526272829"),
    ),
    DiagnosticVector(
        vector_id="known-negative-v1",
        target=bytes.fromhex("d79f844a0369d048"),
        first_group=0x12F684C27,
        end_group=0x12F684C28,
        expected_candidate=None,
    ),
)

DIAGNOSTIC_VECTORS = (
    DiagnosticVector(
        vector_id="known-positive-v2",
        target=bytes.fromhex("eef6b057f92c7692"),
        first_group=0,
        end_group=1,
        expected_candidate=bytes(7),
    ),
    DiagnosticVector(
        vector_id="known-negative-v2",
        target=bytes.fromhex("eef6b057f92c7692"),
        first_group=1,
        end_group=2,
        expected_candidate=None,
    ),
)

ALL_DIAGNOSTIC_VECTORS = LEGACY_DIAGNOSTIC_VECTORS + DIAGNOSTIC_VECTORS
DIAGNOSTIC_BY_ID = {vector.vector_id: vector for vector in ALL_DIAGNOSTIC_VECTORS}
if len(DIAGNOSTIC_BY_ID) != len(ALL_DIAGNOSTIC_VECTORS):
    raise RuntimeError("diagnostic vector identifiers must be unique")
