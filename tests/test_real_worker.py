"""End-to-end contract test using the pinned production C++ worker.

The ordinary API tests deliberately drive HTTP with Flask's test client so they
can isolate protocol and integrity-policy cases. This harness covers the boundary
that those tests cannot: real libcurl requests, durable SQLite identity, worker
JSON parsing, the CPU search backend and server persistence in one known-key run.
CI supplies the worker binary built from the pinned client submodule. Local runs
skip the test unless ``KEYSEARCHER_WORKER_BINARY`` names a binary.
"""

import os
import subprocess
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


def test_pinned_cpu_worker_finds_and_persists_known_key(
    postgres_app, tmp_path: Path
) -> None:
    """Exercise registration, trust, allocation, search and accepted completion."""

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
        completion = database.session.scalar(select(CompletionResult))
        work_unit = database.session.scalar(select(WorkUnit))
        assert campaign is not None
        assert report is not None
        assert completion is not None
        assert work_unit is not None
        assert report.candidate_key == KNOWN_CANDIDATE
        assert report.verification_state == "verified"
        assert report.disclosed_at is None
        assert completion.outcome == "candidate_reported"
        assert completion.accepted is True
        assert work_unit.validation_state == "validated"
        assert campaign.validated_candidates == work_unit.candidate_count
