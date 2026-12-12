"""Typed Python boundary to the pinned portable CMD05 reference library.

The native library owns cipher and canonical keyspace arithmetic. This module
validates Python inputs, translates the stable C status codes, and stores the
loaded library on each Flask application. It contains no duplicate crypto logic.
"""

import ctypes
from dataclasses import dataclass
from pathlib import Path

from flask import Flask, current_app

KEY_SIZE = 7
OUTPUT_SIZE = 8
CANONICAL_GROUP_COUNT = 511**3 * 256

_STATUS_OK = 0
_STATUS_NULL_ARGUMENT = 1
_STATUS_OUT_OF_RANGE = 2


class ReferenceError(RuntimeError):
    """Raised when the native reference cannot complete a valid operation."""


class _NativeKey(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_uint8 * KEY_SIZE)]


class _NativeOutput(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_uint8 * OUTPUT_SIZE)]


@dataclass(frozen=True)
class ReferenceState:
    """Configured native library owned by one Flask application."""

    library: ctypes.CDLL


def _configure_library(path: Path) -> ctypes.CDLL:
    if not path.is_file():
        raise ReferenceError(f"CMD05 reference library does not exist: {path}")
    try:
        library = ctypes.CDLL(str(path))
    except OSError as error:
        raise ReferenceError(
            f"cannot load CMD05 reference library {path}: {error}"
        ) from error

    library.keysearcher_cmd05_verifies.argtypes = [
        ctypes.POINTER(_NativeKey),
        ctypes.POINTER(_NativeOutput),
        ctypes.POINTER(ctypes.c_int),
    ]
    library.keysearcher_cmd05_verifies.restype = ctypes.c_int
    library.keysearcher_cmd05_encode_fibre_group.argtypes = [
        ctypes.POINTER(_NativeKey),
        ctypes.POINTER(ctypes.c_uint64),
    ]
    library.keysearcher_cmd05_encode_fibre_group.restype = ctypes.c_int
    library.keysearcher_cmd05_fibre_size.argtypes = [
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    library.keysearcher_cmd05_fibre_size.restype = ctypes.c_int
    library.keysearcher_cmd05_candidate_prefix.argtypes = [
        ctypes.c_uint64,
        ctypes.POINTER(ctypes.c_uint64),
    ]
    library.keysearcher_cmd05_candidate_prefix.restype = ctypes.c_int
    return library


def _check_status(status: int, operation: str) -> None:
    if status == _STATUS_OK:
        return
    if status == _STATUS_NULL_ARGUMENT:
        raise ReferenceError(f"{operation} passed a null native argument")
    if status == _STATUS_OUT_OF_RANGE:
        raise ValueError(f"{operation} argument is outside the canonical range")
    raise ReferenceError(f"{operation} failed with native status {status}")


def _key(value: bytes) -> _NativeKey:
    if len(value) != KEY_SIZE:
        raise ValueError(f"CMD05 key must contain exactly {KEY_SIZE} bytes")
    return _NativeKey((ctypes.c_uint8 * KEY_SIZE).from_buffer_copy(value))


def _output(value: bytes) -> _NativeOutput:
    if len(value) != OUTPUT_SIZE:
        raise ValueError(f"CMD05 target must contain exactly {OUTPUT_SIZE} bytes")
    return _NativeOutput((ctypes.c_uint8 * OUTPUT_SIZE).from_buffer_copy(value))


class ReferenceVerifier:
    """Application extension exposing stateless authoritative CMD05 operations."""

    extension_key = "keysearcher_reference"

    def init_app(self, app: Flask) -> None:
        """Load and validate the configured shared library during startup."""

        path = Path(app.config["REFERENCE_LIBRARY_PATH"]).resolve()
        app.extensions[self.extension_key] = ReferenceState(_configure_library(path))

    @property
    def _library(self) -> ctypes.CDLL:
        return current_app.extensions[self.extension_key].library

    def verifies(self, key: bytes, target: bytes) -> bool:
        """Return whether one seven-byte key produces the eight-byte target."""

        native_key = _key(key)
        native_target = _output(target)
        matches = ctypes.c_int()
        status = self._library.keysearcher_cmd05_verifies(
            ctypes.byref(native_key), ctypes.byref(native_target), ctypes.byref(matches)
        )
        _check_status(status, "CMD05 verification")
        return matches.value == 1

    def fibre_group(self, key: bytes) -> int:
        """Return the canonical fibre group containing a seven-byte key."""

        native_key = _key(key)
        group = ctypes.c_uint64()
        status = self._library.keysearcher_cmd05_encode_fibre_group(
            ctypes.byref(native_key), ctypes.byref(group)
        )
        _check_status(status, "CMD05 fibre encoding")
        return group.value

    def fibre_size(self, group: int) -> int:
        """Return the exact candidate count in one canonical fibre."""

        if group < 0:
            raise ValueError("CMD05 fibre group cannot be negative")
        count = ctypes.c_uint32()
        status = self._library.keysearcher_cmd05_fibre_size(group, ctypes.byref(count))
        _check_status(status, "CMD05 fibre sizing")
        return count.value

    def candidate_prefix(self, group: int) -> int:
        """Return candidates in canonical groups before the endpoint."""

        if group < 0:
            raise ValueError("CMD05 fibre endpoint cannot be negative")
        count = ctypes.c_uint64()
        status = self._library.keysearcher_cmd05_candidate_prefix(
            group, ctypes.byref(count)
        )
        _check_status(status, "CMD05 candidate prefix")
        return count.value

    def candidate_count(self, first_group: int, end_group: int) -> int:
        """Return candidates in a validated half-open canonical group range."""

        if end_group < first_group:
            raise ValueError("CMD05 fibre interval has reversed endpoints")
        return self.candidate_prefix(end_group) - self.candidate_prefix(first_group)


reference_verifier = ReferenceVerifier()
