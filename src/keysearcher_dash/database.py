"""SQLAlchemy engine and request-scoped session ownership.

The extension stores all mutable database resources on the Flask application,
which permits multiple isolated application instances in one test process. A
session is removed after every request or application context, including errors.
"""

from dataclasses import dataclass

from flask import Flask, current_app
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, scoped_session, sessionmaker


@dataclass(frozen=True)
class DatabaseState:
    """Resources owned by one Flask application instance."""

    engine: Engine
    sessions: scoped_session[Session]


class Database:
    """Small Flask extension that owns SQLAlchemy engine and session lifetime."""

    extension_key = "keysearcher_database"

    def init_app(self, app: Flask) -> None:
        """Create the engine and register deterministic session cleanup."""

        engine = create_engine(app.config["DATABASE_URL"], pool_pre_ping=True)
        sessions = scoped_session(
            sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)
        )
        app.extensions[self.extension_key] = DatabaseState(engine, sessions)

        @app.teardown_appcontext
        def remove_session(_exception: BaseException | None) -> None:
            sessions.remove()

    @property
    def state(self) -> DatabaseState:
        """Return resources for the current application context."""

        return current_app.extensions[self.extension_key]

    @property
    def session(self) -> scoped_session[Session]:
        """Return the current context's scoped SQLAlchemy session."""

        return self.state.sessions


database = Database()
