"""Test support for authenticated, pre-qualified worker API fleets.

The helpers create server-side fixtures directly so lifecycle and load tests can
focus on scheduling. Worker requests still cross the real authenticated HTTP and
transaction boundaries.
"""

import base64
import hmac
import uuid
from dataclasses import dataclass

from flask import Flask

from keysearcher_dash.database import database
from keysearcher_dash.diagnostics import DIAGNOSTIC_VECTORS
from keysearcher_dash.models import DiagnosticResult, Executor, Node


@dataclass(frozen=True)
class WorkerIdentity:
    """Public identifiers and bearer headers for one test executor."""

    node_id: uuid.UUID
    executor_id: uuid.UUID
    authorization: dict[str, str]


def idempotent_headers(identity: WorkerIdentity) -> dict[str, str]:
    """Return authentication plus a fresh mutation idempotency key."""

    return {
        **identity.authorization,
        "Idempotency-Key": str(uuid.uuid4()),
    }


def provision_workers(
    application: Flask, count: int, *, trusted: bool = True
) -> list[WorkerIdentity]:
    """Persist executors that passed every active diagnostic vector."""

    identities = []
    with application.app_context():
        pepper = application.config["NODE_CREDENTIAL_PEPPER"]
        now = application.config["TIME_PROVIDER"]()
        for index in range(count):
            credential = index.to_bytes(32, "big")
            encoded_credential = (
                base64.urlsafe_b64encode(credential).decode().rstrip("=")
            )
            node = Node(
                id=uuid.uuid4(),
                credential_digest=hmac.digest(pepper, credential, "sha256"),
            )
            executor = Executor(
                id=uuid.uuid4(),
                node=node,
                backend_kind="cpu",
                worker_version="fleet-test-v1",
                backend_version="cpu-test-v1",
                configuration_fingerprint=f"fleet-test-{index}",
                configuration_generation=0,
                measured_rate=1,
                trusted=trusted,
            )
            results = [
                DiagnosticResult(
                    executor=executor,
                    configuration_generation=0,
                    backend_version=executor.backend_version,
                    configuration_fingerprint=executor.configuration_fingerprint,
                    vector_id=vector.vector_id,
                    reported_outcome=(
                        "candidate_reported"
                        if vector.expected_candidate is not None
                        else "not_found"
                    ),
                    reported_candidate=vector.expected_candidate,
                    passed=True,
                    completed_at=now,
                )
                for vector in DIAGNOSTIC_VECTORS
            ]
            database.session.add_all([node, executor, *results])
            identities.append(
                WorkerIdentity(
                    node.id,
                    executor.id,
                    {"Authorization": f"Bearer {encoded_credential}"},
                )
            )
        database.session.commit()
    return identities


def request_work(application: Flask, identity: WorkerIdentity):
    """Request work through an isolated client and database session."""

    with application.test_client() as client:
        return client.post(
            f"/api/worker/v1/nodes/{identity.node_id}/executors/"
            f"{identity.executor_id}/work",
            json={},
            headers=idempotent_headers(identity),
        )


def complete_not_found(application: Flask, identity: WorkerIdentity, assignment: dict):
    """Submit complete negative evidence through an isolated client session."""

    with application.test_client() as client:
        return client.post(
            f"/api/worker/v1/nodes/{identity.node_id}/assignments/"
            f"{assignment['assignment_id']}/completion",
            json={
                "outcome": "not_found",
                "candidates_tested": assignment["candidate_count"],
                "elapsed_ms": 1,
            },
            headers=idempotent_headers(identity),
        )
