"""Node and executor inspection, trust and revocation commands."""

import unicodedata
import uuid

import click
from flask import Flask, current_app
from flask.cli import with_appcontext
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from keysearcher_dash.command_support import (
    record_administrative_event,
    terminal_field,
)
from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    Executor,
    Node,
    WorkUnit,
)
from keysearcher_dash.telemetry import active_executors


def _validate_public_name(
    _context: click.Context, _parameter: click.Parameter, value: str
) -> str:
    """Validate a Click public-name argument before it reaches durable state."""

    if not value or value != value.strip():
        raise click.BadParameter("must be non-empty without surrounding whitespace")
    if len(value) > 80:
        raise click.BadParameter("must contain at most 80 characters")
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise click.BadParameter("must not contain Unicode control characters")
    return value


@click.command("executor-trust")
@click.argument("executor_id", type=click.UUID)
@with_appcontext
def executor_trust(executor_id: uuid.UUID) -> None:
    """Mark one project-controlled executor as authoritative."""

    executor = database.session.get(Executor, executor_id, with_for_update=True)
    if executor is None:
        raise click.ClickException(f"executor does not exist: {executor_id}")
    if executor.trusted:
        click.echo(f"executor already trusted: {executor.id}")
        return
    executor.trusted = True
    record_administrative_event("executor_trusted", executor.id)
    database.session.commit()
    click.echo(f"trusted {executor.id}")


@click.command("executor-untrust")
@click.argument("executor_id", type=click.UUID)
@with_appcontext
def executor_untrust(executor_id: uuid.UUID) -> None:
    """Remove authoritative status from one controlled executor."""

    executor = database.session.get(Executor, executor_id, with_for_update=True)
    if executor is None:
        raise click.ClickException(f"executor does not exist: {executor_id}")
    if not executor.trusted:
        click.echo(f"executor already untrusted: {executor.id}")
        return
    executor.trusted = False
    record_administrative_event("executor_untrusted", executor.id)
    database.session.commit()
    click.echo(f"untrusted {executor.id}")


@click.command("node-list")
@click.option(
    "--active-campaign",
    is_flag=True,
    help="Show only nodes assigned work in the active campaign.",
)
@with_appcontext
def node_list(active_campaign: bool) -> None:
    """List node identity and contribution state without credentials."""

    campaign = database.session.scalar(
        select(Campaign).where(Campaign.state == "active").limit(1)
    )
    if active_campaign and campaign is None:
        raise click.ClickException("no active campaign exists")

    query = select(Node).options(selectinload(Node.executors))
    if active_campaign:
        query = (
            query.join(Executor, Executor.node_id == Node.id)
            .join(Assignment, Assignment.executor_id == Executor.id)
            .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
            .where(WorkUnit.campaign_id == campaign.id)
            .distinct()
        )
    nodes = database.session.scalars(query.order_by(Node.registered_at, Node.id)).all()

    active_executor_ids = set()
    if campaign is not None:
        active_executor_ids = {
            executor.executor_id
            for executor in active_executors(
                database.session,
                campaign.id,
                current_app.config["TIME_PROVIDER"](),
            )
        }
    click.echo(
        "node_id\tpublic_name\texecutors\ttrusted_executors\tactive_executors\t"
        "active_trusted_executors\tregistered_at\trevoked_at\t"
        "first_accepted_result_at"
    )
    for node in nodes:
        accepted_at = (
            node.first_accepted_result_at.isoformat()
            if node.first_accepted_result_at
            else "-"
        )
        public_name = terminal_field(node.public_name) if node.public_name else "-"
        trusted_count = sum(executor.trusted for executor in node.executors)
        active_count = sum(
            executor.id in active_executor_ids for executor in node.executors
        )
        active_trusted_count = sum(
            executor.id in active_executor_ids and executor.trusted
            for executor in node.executors
        )
        click.echo(
            f"{node.id}\t{public_name}\t{len(node.executors)}\t"
            f"{trusted_count}\t{active_count}\t{active_trusted_count}\t"
            f"{node.registered_at.isoformat()}\t"
            f"{node.revoked_at.isoformat() if node.revoked_at else '-'}\t"
            f"{accepted_at}"
        )


def _set_node_executor_trust(node_id: uuid.UUID, *, trusted: bool) -> None:
    """Apply one reviewed trust decision to every current executor on a node."""

    node = database.session.get(Node, node_id, with_for_update=True)
    if node is None:
        raise click.ClickException(f"node does not exist: {node_id}")
    executors = database.session.scalars(
        select(Executor)
        .where(Executor.node_id == node_id)
        .order_by(Executor.registered_at, Executor.id)
        .with_for_update()
    ).all()
    if not executors:
        raise click.ClickException(f"node has no registered executors: {node_id}")

    changed = 0
    event_type = "executor_trusted" if trusted else "executor_untrusted"
    for executor in executors:
        if executor.trusted == trusted:
            continue
        executor.trusted = trusted
        record_administrative_event(event_type, executor.id)
        changed += 1
    database.session.commit()

    state = "trusted" if trusted else "untrusted"
    unchanged = len(executors) - changed
    click.echo(
        f"{state} {changed} executor(s) for node {node_id}; {unchanged} already {state}"
    )


@click.command("node-trust")
@click.argument("node_id", type=click.UUID)
@with_appcontext
def node_trust(node_id: uuid.UUID) -> None:
    """Trust all executors currently registered to one controlled node."""

    _set_node_executor_trust(node_id, trusted=True)


@click.command("node-untrust")
@click.argument("node_id", type=click.UUID)
@with_appcontext
def node_untrust(node_id: uuid.UUID) -> None:
    """Untrust all executors currently registered to one node."""

    _set_node_executor_trust(node_id, trusted=False)


@click.command("node-name-set")
@click.argument("node_id", type=click.UUID)
@click.argument("public_name", callback=_validate_public_name)
@with_appcontext
def node_name_set(node_id: uuid.UUID, public_name: str) -> None:
    """Set the contributor name shown for a node with accepted work."""

    node = database.session.get(Node, node_id, with_for_update=True)
    if node is None:
        raise click.ClickException(f"node does not exist: {node_id}")
    if node.public_name == public_name:
        click.echo(f"node public name is already set: {node_id}")
        return
    previous_name = node.public_name
    node.public_name = public_name
    record_administrative_event(
        "node_public_name_changed",
        node.id,
        {"previous_name": previous_name, "new_name": public_name},
    )
    database.session.commit()
    click.echo(f"set public name for {node.id}: {public_name}")


@click.command("node-name-clear")
@click.argument("node_id", type=click.UUID)
@with_appcontext
def node_name_clear(node_id: uuid.UUID) -> None:
    """Return a contributor node to its shortened public identifier."""

    node = database.session.get(Node, node_id, with_for_update=True)
    if node is None:
        raise click.ClickException(f"node does not exist: {node_id}")
    if node.public_name is None:
        click.echo(f"node public name is already clear: {node_id}")
        return
    previous_name = node.public_name
    node.public_name = None
    record_administrative_event(
        "node_public_name_changed",
        node.id,
        {"previous_name": previous_name, "new_name": None},
    )
    database.session.commit()
    click.echo(f"cleared public name for {node.id}")


@click.command("executor-list")
@click.option("--node", "node_id", type=click.UUID)
@with_appcontext
def executor_list(node_id: uuid.UUID | None) -> None:
    """List compute backends and their trust and benchmark state."""

    query = select(Executor).order_by(Executor.registered_at, Executor.id)
    if node_id is not None:
        query = query.where(Executor.node_id == node_id)
    executors = database.session.scalars(query).all()
    click.echo(
        "executor_id\tnode_id\tbackend\tworker_version\tbackend_version\t"
        "configuration_fingerprint\tmeasured_rate\tgeneration\ttrusted\t"
        "last_seen_at"
    )
    for executor in executors:
        click.echo(
            f"{executor.id}\t{executor.node_id}\t{executor.backend_kind}\t"
            f"{terminal_field(executor.worker_version)}\t"
            f"{terminal_field(executor.backend_version)}\t"
            f"{terminal_field(executor.configuration_fingerprint)}\t"
            f"{executor.measured_rate or '-'}\t"
            f"{executor.configuration_generation}\t"
            f"{str(executor.trusted).lower()}\t{executor.last_seen_at.isoformat()}"
        )


@click.command("node-revoke")
@click.argument("node_id", type=click.UUID)
@with_appcontext
def node_revoke(node_id: uuid.UUID) -> None:
    """Revoke one anonymous node credential and record the decision."""

    node = database.session.get(Node, node_id, with_for_update=True)
    if node is None:
        raise click.ClickException(f"node does not exist: {node_id}")
    if node.revoked_at is not None:
        click.echo(f"node is already revoked: {node_id}")
        return
    node.revoked_at = current_app.config["TIME_PROVIDER"]()
    record_administrative_event("node_revoked", node.id)
    database.session.commit()
    click.echo(f"revoked {node.id}")


def register_identity_commands(app: Flask) -> None:
    """Register this administration command group."""

    commands = (
        executor_trust,
        executor_untrust,
        node_list,
        node_trust,
        node_untrust,
        node_name_set,
        node_name_clear,
        executor_list,
        node_revoke,
    )
    for command in commands:
        app.cli.add_command(command)
