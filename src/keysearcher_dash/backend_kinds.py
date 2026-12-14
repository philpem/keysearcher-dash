"""Authoritative compute-backend identifiers accepted by the control plane.

Backend kinds are protocol data: they are persisted with executors, assignments
and reputation profiles and are returned through the worker API. Keep the
application validator, SQLAlchemy constraints and public labels derived from
this module. An Alembic migration must still record every historical database
constraint literally so old revisions remain reproducible after this module
changes.
"""

BUILT_IN_BACKEND_KINDS = ("cpu", "cuda", "fpga")
OPTIONAL_GPU_BACKEND_KINDS = ("hip", "sycl")
BACKEND_KINDS = BUILT_IN_BACKEND_KINDS + OPTIONAL_GPU_BACKEND_KINDS
BACKEND_KIND_SET = frozenset(BACKEND_KINDS)
BACKEND_KIND_LABEL = ", ".join(BACKEND_KINDS)
BACKEND_KIND_PUBLIC_LABELS = {
    "cpu": "CPU",
    "cuda": "GPU (CUDA)",
    "fpga": "FPGA",
    "hip": "GPU (HIP)",
    "sycl": "GPU (SYCL)",
}
BACKEND_KIND_CHECK_SQL = (
    "backend_kind IN (" + ", ".join(f"'{kind}'" for kind in BACKEND_KINDS) + ")"
)
