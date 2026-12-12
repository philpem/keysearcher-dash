"""Test-only worker protocol simulator for deliberately incorrect evidence.

This process communicates only through worker API v1 and has no application or
database imports. It is intentionally separate from the production C++ client so
fault injection can never become a client runtime option. The simulator accepts
only a loopback server and emits a credential-free JSON transcript summary.
"""

import argparse
import base64
import json
import secrets
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any


def _validated_server(server: str) -> str:
    """Return a normalized loopback HTTP origin or reject the target."""

    parsed = urllib.parse.urlsplit(server)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("the fault simulator accepts only a loopback HTTP origin")
    return server.rstrip("/")


def _request(
    server: str,
    path: str,
    body: dict[str, Any],
    credential: str | None = None,
    method: str = "POST",
) -> tuple[int, dict[str, Any]]:
    """Send one worker API mutation with a fresh idempotency key."""

    headers = {
        "Content-Type": "application/json",
        "Idempotency-Key": str(uuid.uuid4()),
        "User-Agent": "keysearcher-test-simulator/1",
    }
    if credential is not None:
        headers["Authorization"] = f"Bearer {credential}"
    # main() restricts the server to loopback HTTP before any request is made.
    request = urllib.request.Request(  # noqa: S310
        server + path,
        data=json.dumps(body, separators=(",", ":")).encode(),
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise RuntimeError(f"{path} returned HTTP {error.code}: {detail}") from error


def _require_status(operation: str, status: int, expected: int) -> None:
    if status != expected:
        raise RuntimeError(f"{operation} returned HTTP {status}; expected {expected}")


def simulate_false_negative(server: str) -> dict[str, str]:
    """Register one contributor and falsely complete its first WU as not found."""

    server = _validated_server(server)
    node_id = str(uuid.uuid4())
    executor_id = str(uuid.uuid4())
    credential = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")
    status, _body = _request(
        server,
        "/api/worker/v1/nodes",
        {"node_id": node_id, "credential": credential},
    )
    _require_status("node registration", status, 201)
    executor_path = f"/api/worker/v1/nodes/{node_id}/executors/{executor_id}"
    status, _body = _request(
        server,
        executor_path,
        {"backend_kind": "cpu", "worker_version": "fault-simulator/1"},
        credential,
        method="PUT",
    )
    _require_status("executor registration", status, 201)
    status, _body = _request(
        server,
        executor_path + "/benchmark",
        {"candidates_per_second": 1},
        credential,
    )
    _require_status("benchmark", status, 200)
    status, work_response = _request(server, executor_path + "/work", {}, credential)
    _require_status("work allocation", status, 201)
    assignment = work_response["assignment"]
    assignment_id = assignment["assignment_id"]
    completion_path = (
        f"/api/worker/v1/nodes/{node_id}/assignments/{assignment_id}/completion"
    )
    status, completion = _request(
        server,
        completion_path,
        {
            "outcome": "not_found",
            "candidates_tested": assignment["candidate_count"],
            "elapsed_ms": 1,
        },
        credential,
    )
    _require_status("false-negative completion", status, 201)
    return {
        "node_id": node_id,
        "executor_id": executor_id,
        "assignment_id": assignment_id,
        "accepted": str(completion["accepted"]).lower(),
        "validation_state": completion["validation_state"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True)
    arguments = parser.parse_args()
    try:
        transcript = simulate_false_negative(arguments.server)
    except (RuntimeError, TypeError, KeyError, ValueError) as error:
        print(f"api_worker_simulator: {error}", file=sys.stderr)
        return 1
    print(json.dumps(transcript, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
