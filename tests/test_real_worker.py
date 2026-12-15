"""End-to-end tests using real workers and an isolated fault simulator.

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
import re
import subprocess
import sys
import threading
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from sqlalchemy import select
from werkzeug.serving import make_server

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Campaign,
    CandidateReport,
    CompletionResult,
    DiagnosticResult,
    Executor,
    WorkUnit,
)

KNOWN_GROUP = 0x12F684C26
KNOWN_CANDIDATE = bytes.fromhex("23242526272829")
KNOWN_TARGET = "d79f844a0369d048"
REGISTRATION_PATTERN = re.compile(
    r"Node (?P<node>[0-9a-f-]+), executor (?P<executor>[0-9a-f-]+) registered\."
)


def test_fault_simulator_requires_exact_campaign_for_remote_target() -> None:
    """Keep deliberate false evidence scoped to an explicit HTTPS campaign."""

    simulator = Path(__file__).parent / "support" / "api_worker_simulator.py"
    missing_campaign = subprocess.run(  # noqa: S603
        [sys.executable, str(simulator), "--server", "https://staging.example"],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert missing_campaign.returncode == 1
    assert "requires --expected-campaign-id" in missing_campaign.stderr

    insecure_remote = subprocess.run(  # noqa: S603
        [
            sys.executable,
            str(simulator),
            "--server",
            "http://staging.example",
            "--expected-campaign-id",
            "00000000-0000-0000-0000-000000000001",
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )
    assert insecure_remote.returncode == 1
    assert "requires HTTPS" in insecure_remote.stderr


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
    # Human-facing worker records use stderr so stdout remains available for
    # machine-readable modes. Retain both streams for interoperability checks.
    return result.stdout + result.stderr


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


def _registered_identity(output: str) -> tuple[str, str]:
    """Extract the public node and executor identifiers from worker output."""

    match = REGISTRATION_PATTERN.search(output)
    assert match is not None, f"worker did not report its identity:\n{output}"
    return match.group("node"), match.group("executor")


def _verified_candidate(runner, campaign_slug: str) -> tuple[str, str, str] | None:
    """Return report, node and executor IDs for the first verified candidate."""

    listing = runner.invoke(args=["candidate-list", "--campaign", campaign_slug])
    assert listing.exit_code == 0, listing.output
    rows = listing.output.splitlines()[1:]
    if rows == ["no verified candidates"]:
        return None
    assert rows, f"candidate-list returned no result row:\n{listing.output}"
    columns = rows[0].split("\t")
    assert len(columns) == 7, f"unexpected candidate-list row: {rows[0]}"
    (
        report_id,
        candidate,
        _verification,
        _disclosure,
        node_id,
        executor_id,
        _received,
    ) = columns
    assert candidate == KNOWN_CANDIDATE.hex()
    return report_id, node_id, executor_id


def _http_status_page(server_url: str) -> str:
    """Fetch the public dashboard over the same network boundary as a browser."""

    # The server URL is constructed locally from Werkzeug's bound loopback port.
    with urllib.request.urlopen(server_url, timeout=5) as response:  # noqa: S310
        assert response.status == 200
        return response.read().decode()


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
        assert "Registered node" in registration_output
        assert "Name this contributor node:" in registration_output
        assert "/profile?token=" in registration_output

        with postgres_app.app_context():
            executor = database.session.scalar(select(Executor))
            assert executor is not None
            # A newly registered backend starts at generation zero. This is a
            # valid wire value, not a missing identity; the real client must
            # complete both diagnostics before any fingerprint change occurs.
            assert executor.configuration_generation == 0
            assert executor.hardware_model is not None
            executor_id = str(executor.id)
        trust = runner.invoke(args=["executor-trust", executor_id])
        assert trust.exit_code == 0, trust.output

        search_output = _run_worker(worker, server_url, state_path, "--once")
        assert "found 1" in search_output
        assert "Passed backend diagnostic known-positive-v2" in search_output
        assert "Passed backend diagnostic known-negative-v2" in search_output
        simulator_transcript = _run_false_negative_simulator(server_url)
        assert simulator_transcript["passed"] == "false"
        assert simulator_transcript["diagnostic_id"] == "known-positive-v2"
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
        diagnostic_results = list(database.session.scalars(select(DiagnosticResult)))
        assert campaign is not None
        assert report is not None
        assert work_unit is not None
        assert len(completions) == 1
        trusted_completion = completions[0]
        assert report.candidate_key == KNOWN_CANDIDATE
        assert report.verification_state == "verified"
        assert report.disclosed_at is None
        assert trusted_completion.outcome == "candidate_reported"
        assert work_unit.validation_state == "validated"
        assert campaign.validated_candidates == work_unit.candidate_count
        assert {result.configuration_generation for result in diagnostic_results} == {0}
        trusted_diagnostics = [result for result in diagnostic_results if result.passed]
        failed_diagnostics = [
            result for result in diagnostic_results if not result.passed
        ]
        assert {result.vector_id for result in trusted_diagnostics} == {
            "known-positive-v2",
            "known-negative-v2",
        }
        assert len(failed_diagnostics) == 1
        assert failed_diagnostics[0].vector_id == "known-positive-v2"


@pytest.mark.staging
@pytest.mark.skipif(
    os.environ.get("KEYSEARCHER_RUN_STAGING") != "1",
    reason="Campaign A is an explicit staging rehearsal",
)
def test_staging_campaign_a_two_trusted_workers(postgres_app, tmp_path: Path) -> None:
    """Find, accept and disclose a known key using only production boundaries.

    Campaign A deliberately performs no direct database reads or writes after
    activation. Operators register and trust two durable worker identities,
    activate a bounded campaign, observe candidate evidence, stop allocation and
    disclose the result through the same CLI and HTTP surfaces used in production.
    """

    worker = _worker_binary()
    runner = postgres_app.test_cli_runner()
    campaign_slug = "staging-a"
    creation = runner.invoke(
        args=[
            "campaign-create",
            "--slug",
            campaign_slug,
            "--name",
            "Staging Campaign A",
            "--kind",
            "test",
            "--target",
            KNOWN_TARGET,
            "--first-group",
            str(KNOWN_GROUP),
            "--end-group",
            str(KNOWN_GROUP + 256),
            "--work-seconds",
            "1",
        ]
    )
    assert creation.exit_code == 0, creation.output

    postgres_app.config["TRUSTED_HOSTS"] = ["127.0.0.1"]
    server = make_server("127.0.0.1", 0, postgres_app, threaded=True)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    server_url = f"http://127.0.0.1:{server.server_port}"
    state_paths = [tmp_path / "worker-a.db", tmp_path / "worker-b.db"]
    try:
        identities = []
        for state_path in state_paths:
            output = _run_worker(worker, server_url, state_path, "--register-only")
            identities.append(_registered_identity(output))
        assert identities[0] != identities[1]

        for _node_id, executor_id in identities:
            trust = runner.invoke(args=["executor-trust", executor_id])
            assert trust.exit_code == 0, trust.output

        activation = runner.invoke(args=["campaign-activate", campaign_slug])
        assert activation.exit_code == 0, activation.output

        completed_by_worker = [False, False]
        candidate_evidence = None
        # Each invocation is intentionally bounded to one work unit. Concurrent
        # rounds exercise serialized allocation while retaining two live leases.
        # The known fibre is deliberately first, making discovery independent
        # of host speed. A second round is retained only for clear diagnostics
        # if concurrent startup happens to delay the candidate-bearing worker.
        for _round in range(2):
            with ThreadPoolExecutor(max_workers=2) as pool:
                worker_runs = [
                    pool.submit(_run_worker, worker, server_url, state_path, "--once")
                    for state_path in state_paths
                ]
                outputs = [run.result() for run in worker_runs]
            completed_by_worker = [
                previous or "Completed " in output
                for previous, output in zip(completed_by_worker, outputs, strict=True)
            ]
            candidate_evidence = _verified_candidate(runner, campaign_slug)
            if candidate_evidence is not None:
                break

        assert all(completed_by_worker), "both workers must complete real work"
        assert candidate_evidence is not None, "bounded campaign did not find the key"
        candidate_report_id, candidate_node_id, candidate_executor_id = (
            candidate_evidence
        )
        assert (candidate_node_id, candidate_executor_id) in identities

        status = runner.invoke(args=["campaign-status", campaign_slug])
        assert status.exit_code == 0, status.output
        assert "state: active" in status.output
        assert "peak_active_workers: 2" in status.output
        status_values = dict(
            line.split(": ", 1) for line in status.output.splitlines() if ": " in line
        )
        assert int(status_values["allocated_candidates"]) > 0
        assert (
            status_values["validated_candidates"]
            == status_values["allocated_candidates"]
        )

        completion = runner.invoke(
            args=["campaign-complete", campaign_slug, candidate_report_id]
        )
        assert completion.exit_code == 0, completion.output
        withheld_page = _http_status_page(server_url)
        assert 'state-completed">completed' in withheld_page
        assert "Details remain private until the planned disclosure" in withheld_page
        assert KNOWN_CANDIDATE.hex() not in withheld_page

        disclosure = runner.invoke(args=["candidate-disclose", candidate_report_id])
        assert disclosure.exit_code == 0, disclosure.output
        disclosed_page = _http_status_page(server_url)
        assert KNOWN_CANDIDATE.hex() in disclosed_page
        for node_id, executor_id in identities:
            # Node identities are public only after accepted work and remain
            # redacted; executor identities remain CLI-only provenance.
            assert f"{node_id[:8]}…{node_id[-4:]}" in disclosed_page
            listing = runner.invoke(args=["executor-list", executor_id])
            assert listing.exit_code == 0, listing.output
            assert executor_id in listing.output
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=5)

    assert not server_thread.is_alive()
