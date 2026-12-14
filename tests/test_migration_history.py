"""Verify that every released database schema remains upgradeable to head.

Each starting revision gets a disposable PostgreSQL database. This isolates the
schema histories from the normal integration database and ensures an earlier
revision cannot leave objects behind that make a later case pass accidentally.
"""

import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from psycopg import sql
from sqlalchemy.engine import URL, make_url


def _released_revisions() -> list[str]:
    configuration = Config("alembic.ini")
    revisions = ScriptDirectory.from_config(configuration).walk_revisions()
    return [revision.revision for revision in reversed(list(revisions))]


def _psycopg_parameters(database_url: URL, database: str) -> dict[str, object]:
    """Translate the SQLAlchemy URL into explicit psycopg connection fields."""

    return {
        "dbname": database,
        "user": database_url.username,
        "password": database_url.password,
        "host": database_url.host,
        "port": database_url.port,
    }


@contextmanager
def _temporary_database(database_url: URL) -> Iterator[URL]:
    """Create and reliably remove one isolated migration-test database."""

    database_name = f"keysearcher_migration_{uuid.uuid4().hex}"
    administrative_database = database_url.database or "postgres"
    parameters = _psycopg_parameters(database_url, administrative_database)

    with psycopg.connect(**parameters, autocommit=True) as connection:
        connection.execute(
            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name))
        )

    try:
        yield database_url.set(database=database_name)
    finally:
        with psycopg.connect(**parameters, autocommit=True) as connection:
            connection.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(
                    sql.Identifier(database_name)
                )
            )


@pytest.mark.parametrize("starting_revision", _released_revisions())
def test_upgrade_from_every_released_schema(
    monkeypatch: pytest.MonkeyPatch,
    starting_revision: str,
) -> None:
    """Materialize one released schema and upgrade it through the current head."""

    configured_url = os.environ.get("KEYSEARCHER_DATABASE_URL", "")
    if not configured_url.startswith("postgresql+"):
        pytest.skip("PostgreSQL integration database is not configured")

    database_url = make_url(configured_url)
    with _temporary_database(database_url) as temporary_url:
        monkeypatch.setenv(
            "KEYSEARCHER_DATABASE_URL",
            temporary_url.render_as_string(hide_password=False),
        )
        configuration = Config("alembic.ini")
        command.upgrade(configuration, starting_revision)
        command.upgrade(configuration, "head")

        with psycopg.connect(
            **_psycopg_parameters(temporary_url, temporary_url.database or "")
        ) as connection:
            current_revision = connection.execute(
                "SELECT version_num FROM alembic_version"
            ).fetchone()

        assert current_revision == (_released_revisions()[-1],)
