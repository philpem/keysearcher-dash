"""Test-only worker protocol simulator for deliberately incorrect evidence.

This process communicates only through worker API v1 and has no application or
database imports. It is intentionally separate from the production C++ client so
fault injection can never become a client runtime option. Loopback targets need
no further opt-in. A remote target must use HTTPS and name the exact expected
test-campaign UUID; the simulator checks the assignment before submitting false
evidence. Output is a credential-free JSON transcript summary.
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


def _validated_server(server: str, expected_campaign_id: uuid.UUID | None) -> str:
    """Return a safe test origin or reject insufficient remote safeguards."""

    parsed = urllib.parse.urlsplit(server)
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("server must be an HTTP(S) origin without credentials")
    is_loopback = parsed.hostname in {"127.0.0.1", "localhost"}
    if is_loopback and parsed.scheme != "http":
        raise ValueError("loopback fault simulation requires HTTP")
    if not is_loopback and parsed.scheme != "https":
        raise ValueError("remote fault simulation requires HTTPS")
    if not is_loopback and expected_campaign_id is None:
        raise ValueError("remote fault simulation requires --expected-campaign-id")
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


def simulate_false_negative(
    server: str, expected_campaign_id: uuid.UUID | None = None
) -> dict[str, str]:
    """Register one contributor and falsely complete its first WU as not found."""

    server = _validated_server(server, expected_campaign_id)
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
        {
            "backend_kind": "cpu",
            "worker_version": "fault-simulator/1",
            "backend_version": "cpu-test-v1",
            "configuration_fingerprint": "cpu-test-v1.threads-1",
        },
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
    while True:
        status, work_response = _request(
            server, executor_path + "/work", {}, credential
        )
        _require_status("diagnostic allocation", status, 201)
        diagnostic = work_response.get("diagnostic")
        if diagnostic is None:
            break
        active_campaign_id = diagnostic.get("active_campaign_id")
        if expected_campaign_id is not None and active_campaign_id != str(
            expected_campaign_id
        ):
            raise RuntimeError(
                "refusing diagnostic fault injection: active campaign "
                f"{active_campaign_id!r} does not match {expected_campaign_id}"
            )
        diagnostic_id = diagnostic["diagnostic_id"]
        status, result = _request(
            server,
            executor_path + f"/diagnostics/{diagnostic_id}",
            {
                "configuration_generation": diagnostic["configuration_generation"],
                "outcome": "not_found",
            },
            credential,
        )
        _require_status("false diagnostic completion", status, 201)
        if not result["passed"]:
            return {
                "node_id": node_id,
                "executor_id": executor_id,
                "diagnostic_id": diagnostic_id,
                "passed": "false",
            }

    assignment = work_response["assignment"]
    assignment_id = assignment["assignment_id"]
    completion_path = (
        f"/api/worker/v1/nodes/{node_id}/assignments/{assignment_id}/completion"
    )
    campaign_id = uuid.UUID(assignment["campaign_id"])
    if expected_campaign_id is not None and campaign_id != expected_campaign_id:
        # Release the accidentally leased unit without claiming any search
        # result. This keeps a mistyped campaign UUID from delaying real work.
        release_status, _release = _request(
            server,
            completion_path,
            {"outcome": "execution_error", "candidates_tested": 0, "elapsed_ms": 1},
            credential,
        )
        _require_status("mismatched campaign lease release", release_status, 201)
        raise RuntimeError(
            f"assigned campaign {campaign_id}; expected {expected_campaign_id}"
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
        "campaign_id": str(campaign_id),
        "assignment_id": assignment_id,
        "accepted": str(completion["accepted"]).lower(),
        "validation_state": completion["validation_state"],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--server", required=True)
    parser.add_argument("--expected-campaign-id", type=uuid.UUID)
    arguments = parser.parse_args()
    try:
        transcript = simulate_false_negative(
            arguments.server, arguments.expected_campaign_id
        )
    except (RuntimeError, TypeError, KeyError, ValueError) as error:
        print(f"api_worker_simulator: {error}", file=sys.stderr)
        return 1
    print(json.dumps(transcript, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
