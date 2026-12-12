"""End-to-end contract test using the real worker and isolated fault simulator.

The ordinary API tests deliberately drive HTTP with Flask's test client so they
can isolate protocol and integrity-policy cases. This harness covers the boundary
that those tests cannot: real libcurl requests, durable SQLite identity, worker
JSON parsing, the CPU search backend and server persistence in one known-key run.
It then proves that a separate API-only process cannot replace that canonical
evidence with a false negative. CI supplies the worker binary built from the
pinned client submodule. Local runs skip the test unless
``KEYSEARCHER_WORKER_BINARY`` names a binary.
"""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from sqlalchemy import select
from werkzeug.serving import make_server

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Campaign,
    CandidateReport,
    CompletionResult,
    Executor,
    ReputationProfile,
    ValidationEvent,
    WorkUnit,
)

KNOWN_GROUP = 0x12F684C26
KNOWN_CANDIDATE = bytes.fromhex("23242526272829")
KNOWN_TARGET = "d79f844a0369d048"


def _worker_binary() -> Path:
    configured_path = os.environ.get("KEYSEARCHER_WORKER_BINARY")
    if configured_path is None:
        pytest.skip("compiled C++ worker was not supplied")
    worker = Path(configured_path).resolve()
    if not worker.is_file():
        pytest.fail(f"KEYSEARCHER_WORKER_BINARY does not name a file: {worker}")
    return worker


def _run_worker(worker: Path, server_url: str, state_path: Path, *options: str) -> str:
    """Run one bounded worker invocation and retain diagnostics on failure."""

    # CI or the local test operator explicitly selects this executable; no
    # network response or other untrusted value can choose the program path.
    result = subprocess.run(  # noqa: S603
        [
            str(worker),
            "--server",
            server_url,
            "--state",
            str(state_path),
            *options,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"worker exited with {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    return result.stdout


def _run_false_negative_simulator(server_url: str) -> dict[str, str]:
    """Run the isolated API simulator and return its public transcript."""

    simulator = Path(__file__).parent / "support" / "api_worker_simulator.py"
    result = subprocess.run(  # noqa: S603
        [sys.executable, str(simulator), "--server", server_url],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, (
        f"simulator exited with {result.returncode}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    return json.loads(result.stdout)


def test_real_worker_and_false_negative_simulator(postgres_app, tmp_path: Path) -> None:
    """Accept a real match, then reject and audit a simulated false negative."""

    worker = _worker_binary()
    runner = postgres_app.test_cli_runner()
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            "real-worker",
            "--name",
            "Real worker interoperability",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 1),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output
    activation = runner.invoke(args=["campaign-activate", "real-worker"])
    assert activation.exit_code == 0, activation.output

    # The shared fixture normally accepts Flask's in-process ``localhost``
    # requests. This harness uses an ephemeral loopback port in the Host header.
    postgres_app.config["TRUSTED_HOSTS"] = ["127.0.0.1"]
    server = make_server("127.0.0.1", 0, postgres_app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    server_url = f"http://127.0.0.1:{server.server_port}"
    state_path = tmp_path / "worker.db"
    try:
        registration_output = _run_worker(
            worker, server_url, state_path, "--register-only"
        )
        assert "registered" in registration_output

        with postgres_app.app_context():
            executor = database.session.scalar(select(Executor))
            assert executor is not None
            executor_id = str(executor.id)
        trust = runner.invoke(args=["executor-trust", executor_id])
        assert trust.exit_code == 0, trust.output

        search_output = _run_worker(worker, server_url, state_path)
        assert "found 1" in search_output
        simulator_transcript = _run_false_negative_simulator(server_url)
        assert simulator_transcript["accepted"] == "false"
        assert simulator_transcript["validation_state"] == "validated"
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

    assert not server_thread.is_alive()
    with postgres_app.app_context():
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == "real-worker")
        )
        report = database.session.scalar(select(CandidateReport))
        completions = database.session.scalars(select(CompletionResult)).all()
        work_unit = database.session.scalar(select(WorkUnit))
        simulator_profile = database.session.scalar(
            select(ReputationProfile).where(
                ReputationProfile.worker_version == "fault-simulator/1"
            )
        )
        event_types = set(database.session.scalars(select(ValidationEvent.event_type)))
        assert campaign is not None
        assert report is not None
        assert work_unit is not None
        assert simulator_profile is not None
        assert len(completions) == 2
        trusted_completion = next(item for item in completions if item.accepted)
        false_completion = next(item for item in completions if not item.accepted)
        assert report.candidate_key == KNOWN_CANDIDATE
        assert report.verification_state == "verified"
        assert report.disclosed_at is None
        assert trusted_completion.outcome == "candidate_reported"
        assert false_completion.outcome == "not_found"
        assert work_unit.validation_state == "validated"
        assert campaign.validated_candidates == work_unit.candidate_count
        assert simulator_profile.state == "reset"
        assert simulator_profile.successful_validations == 0
        assert simulator_profile.failed_validations == 1
        assert "qualification_mismatch" in event_types
        assert "reputation_reset" in event_types
