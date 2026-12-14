"""Integration tests for deployment and rollback shell-script boundaries.

The fixture replaces Docker with a command recorder while retaining the real
shell scripts, filesystem permissions, gzip output and image bookkeeping. This
keeps the tests independent of a Docker daemon and exercises the distinction
between a normal deployment, which may call the current application, and a
rollback, which must work when that application cannot start.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CURRENT_IMAGE = "ghcr.io/philpem/keysearcher-dash@sha256:" + "1" * 64
PREVIOUS_IMAGE = "ghcr.io/philpem/keysearcher-dash@sha256:" + "2" * 64
NEW_IMAGE = "ghcr.io/philpem/keysearcher-dash@sha256:" + "3" * 64


def _write_executable(path: Path, contents: str) -> None:
    """Create one executable fixture command with predictable indentation."""

    path.write_text(textwrap.dedent(contents).lstrip(), encoding="utf-8")
    path.chmod(0o755)


def _deployment_fixture(
    tmp_path: Path, *, application_available: bool
) -> dict[str, str]:
    """Create an isolated deployment tree and fake external commands."""

    deployment = tmp_path / "deployment"
    scripts = deployment / "deploy"
    scripts.mkdir(parents=True)
    for name in ("admin.sh", "backup.sh", "deploy.sh", "rollback.sh"):
        shutil.copy2(REPOSITORY_ROOT / "deploy" / name, scripts / name)

    (deployment / "compose.production.yaml").write_text("services: {}\n")
    environment_file = deployment / ".env"
    environment_file.write_text("KEYSEARCHER_DOMAIN=search.invalid\n")
    environment_file.chmod(0o600)
    (deployment / "current-image").write_text(f"{CURRENT_IMAGE}\n")
    (deployment / "previous-image").write_text(f"{PREVIOUS_IMAGE}\n")

    command_directory = tmp_path / "bin"
    command_directory.mkdir()
    docker_log = tmp_path / "docker.log"
    admin_log = tmp_path / "admin.log"
    _write_executable(
        command_directory / "docker",
        """
        #!/bin/sh
        printf '%s\n' "$*" >>"$FAKE_DOCKER_LOG"
        case "$*" in
            *"exec -T database pg_dump"*)
                printf '%s\n' 'CREATE TABLE deployment_test (id integer);'
                ;;
        esac
        """,
    )
    _write_executable(
        scripts / "admin.sh",
        f"""
        #!/bin/sh
        printf '%s\n' "$*" >>"$FAKE_ADMIN_LOG"
        if [ "{str(application_available).lower()}" != "true" ]; then
            exit 1
        fi
        if [ "${{1:-}}" = "--help" ]; then
            printf '%s\n' '  protocol-retention-prune  prune retained protocol rows'
        fi
        """,
    )

    environment = os.environ.copy()
    environment.update(
        {
            "PATH": f"{command_directory}:{environment['PATH']}",
            "KEYSEARCHER_DEPLOY_DIR": str(deployment),
            "KEYSEARCHER_BACKUP_DIR": str(tmp_path / "backups"),
            "FAKE_DOCKER_LOG": str(docker_log),
            "FAKE_ADMIN_LOG": str(admin_log),
        }
    )
    return environment


def _run_script(tmp_path: Path, environment: dict[str, str], *arguments: str):
    """Run one deployment script and retain its diagnostics for assertions."""

    script = Path(environment["KEYSEARCHER_DEPLOY_DIR"]) / "deploy" / arguments[0]
    # The executable path and arguments are repository-owned test fixtures.
    return subprocess.run(  # noqa: S603
        [str(script), *arguments[1:]],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_backup_created(tmp_path: Path) -> None:
    """Require a non-empty compressed dump and its checksum sidecar."""

    backups = list((tmp_path / "backups").glob("keysearcher-*.sql.gz"))
    assert len(backups) == 1
    assert backups[0].stat().st_size > 0
    assert backups[0].with_suffix(".gz.sha256").is_file()


def test_normal_deployment_retains_application_maintenance(tmp_path: Path) -> None:
    """A healthy deployment still prunes protocol rows and runs migrations."""

    environment = _deployment_fixture(tmp_path, application_available=True)
    result = _run_script(tmp_path, environment, "deploy.sh", NEW_IMAGE)

    assert result.returncode == 0, result.stderr
    _assert_backup_created(tmp_path)
    deployment = Path(environment["KEYSEARCHER_DEPLOY_DIR"])
    assert (deployment / "current-image").read_text().strip() == NEW_IMAGE
    assert (deployment / "previous-image").read_text().strip() == CURRENT_IMAGE
    assert "protocol-retention-prune" in Path(environment["FAKE_ADMIN_LOG"]).read_text()
    assert "alembic upgrade head" in Path(environment["FAKE_DOCKER_LOG"]).read_text()


@pytest.mark.parametrize("application_available", [True, False])
def test_rollback_does_not_depend_on_the_current_application(
    tmp_path: Path, application_available: bool
) -> None:
    """Rollback backs up data and restores the image in either app state."""

    environment = _deployment_fixture(
        tmp_path, application_available=application_available
    )
    result = _run_script(tmp_path, environment, "rollback.sh")

    assert result.returncode == 0, result.stderr
    assert "skipping application maintenance for rollback" in result.stdout
    assert "rollback leaves the current database schema unchanged" in result.stdout
    _assert_backup_created(tmp_path)
    deployment = Path(environment["KEYSEARCHER_DEPLOY_DIR"])
    assert (deployment / "current-image").read_text().strip() == PREVIOUS_IMAGE
    assert (deployment / "previous-image").read_text().strip() == CURRENT_IMAGE
    assert not Path(environment["FAKE_ADMIN_LOG"]).exists()
    docker_log = Path(environment["FAKE_DOCKER_LOG"]).read_text()
    assert "alembic upgrade head" not in docker_log
