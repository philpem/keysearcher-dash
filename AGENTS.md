# Keysearcher Dash engineering notes

- This repository owns all server policy: campaign lifecycle, traversal schedules,
  leasing, validation, reputation, progress and disclosure. Workers never decide
  whether evidence is authoritative.
- The OpenAPI document in `openapi/worker-v1.yaml` is the authoritative worker
  protocol. Keep request handling and client fixtures conformant with it.
- Use Python 3.12, Flask, SQLAlchemy 2.x, Alembic and PostgreSQL. SQLite is allowed
  only for unit tests that do not exercise PostgreSQL locking or constraints.
- Browser, node and public principals are separate security domains. Authorization
  is deny-by-default, browser mutations require CSRF protection, and node UUIDs are
  never treated as credentials.
- Do not log credentials, candidate keys or undisclosed candidate evidence.
- Run `uv run ruff check .`, `uv run ruff format --check .`,
  `uv run pytest`, and `uv run alembic upgrade head` before review.
