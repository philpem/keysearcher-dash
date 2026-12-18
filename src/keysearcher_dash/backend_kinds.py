"""Validation and presentation policy for compute-backend identifiers.

Backend kinds are provider-owned protocol data persisted with executors,
assignments and reputation profiles. The control plane validates a stable,
bounded identifier syntax rather than enumerating provider implementations, so
qualification branches can interoperate without a server release. Known kinds
retain friendly public labels and a stable presentation order.
"""

import re
from collections.abc import Iterable

BACKEND_KIND_PATTERN = r"^[a-z][a-z0-9_-]{0,15}$"

BUILT_IN_BACKEND_KINDS = ("cpu", "cuda", "fpga")
OPTIONAL_GPU_BACKEND_KINDS = ("hip", "sycl", "metal")
KNOWN_BACKEND_KINDS = BUILT_IN_BACKEND_KINDS + OPTIONAL_GPU_BACKEND_KINDS

_BACKEND_KIND_ORDER = {
    backend_kind: position for position, backend_kind in enumerate(KNOWN_BACKEND_KINDS)
}
_BACKEND_KIND_PUBLIC_LABELS = {
    "cpu": "CPU",
    "cuda": "GPU (CUDA)",
    "fpga": "FPGA",
    "hip": "GPU (HIP)",
    "sycl": "GPU (SYCL)",
    "metal": "GPU (Metal)",
}


def validate_backend_kind(value: object) -> str:
    """Return a safe backend identifier or reject malformed protocol input."""

    if not isinstance(value, str) or re.fullmatch(BACKEND_KIND_PATTERN, value) is None:
        raise ValueError(
            "backend_kind must be a lowercase 1 to 16 character identifier "
            "starting with a letter and containing only letters, digits, "
            "underscores or hyphens"
        )
    return value


def backend_kind_public_label(backend_kind: str) -> str:
    """Return a friendly label while preserving an unknown provider identity."""

    return _BACKEND_KIND_PUBLIC_LABELS.get(backend_kind, backend_kind.upper())


def backend_kind_sort_key(backend_kind: str) -> tuple[int, int, str]:
    """Sort known kinds by presentation policy, then extensions by identifier."""

    position = _BACKEND_KIND_ORDER.get(backend_kind)
    if position is not None:
        return 0, position, ""
    return 1, 0, backend_kind


def ordered_backend_kinds(backend_kinds: Iterable[str]) -> tuple[str, ...]:
    """Return distinct backend kinds in stable public presentation order."""

    return tuple(sorted(set(backend_kinds), key=backend_kind_sort_key))
