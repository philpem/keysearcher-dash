"""Node and executor inspection, trust and revocation commands."""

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
from keysearcher_dash.public_profiles import public_node_name, validate_public_name
from keysearcher_dash.telemetry import active_executors


def _validate_public_name(
    _context: click.Context, _parameter: click.Parameter, value: str
) -> str:
    """Validate a Click public-name argument before it reaches durable state."""

    if value != value.strip():
        raise click.BadParameter("must be non-empty without surrounding whitespace")
    try:
        validated = validate_public_name(value)
    except ValueError as error:
        raise click.BadParameter(str(error)) from error
    if validated is None:
        raise click.BadParameter("must be non-empty without surrounding whitespace")
    return validated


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
    "--campaign",
    "campaign_slug",
    metavar="SLUG",
    help="Show nodes assigned work in the named campaign.",
)
@click.option(
    "--all-campaigns",
    is_flag=True,
    help="Show every registered node, including nodes outside campaigns.",
)
@with_appcontext
def node_list(campaign_slug: str | None, all_campaigns: bool) -> None:
    """List nodes in the current campaign by default, without credentials."""

    if campaign_slug is not None and all_campaigns:
        raise click.UsageError("--campaign and --all-campaigns are mutually exclusive")
    if campaign_slug is None and not all_campaigns:
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.state == "active").limit(1)
        )
        if campaign is None:
            raise click.ClickException("no active campaign exists")
    elif campaign_slug is not None:
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == campaign_slug)
        )
        if campaign is None:
            raise click.ClickException(f"campaign does not exist: {campaign_slug}")
    else:
        campaign = None

    query = select(Node).options(selectinload(Node.executors))
    if campaign is not None:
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
        "node_id\tpublic_name\tuser_name\tadmin_name_override\t"
        "executors\ttrusted_executors\tactive_executors\t"
        "active_trusted_executors\tregistered_at\trevoked_at\t"
        "first_accepted_result_at"
    )
    for node in nodes:
        accepted_at = (
            node.first_accepted_result_at.isoformat()
            if node.first_accepted_result_at
            else "-"
        )
        effective_name = public_node_name(node)
        public_name = terminal_field(effective_name) if effective_name else "-"
        user_name = terminal_field(node.public_name) if node.public_name else "-"
        admin_name = (
            terminal_field(node.administrator_name_override)
            if node.administrator_name_override
            else "-"
        )
        trusted_count = sum(executor.trusted for executor in node.executors)
        active_count = sum(
            executor.id in active_executor_ids for executor in node.executors
        )
        active_trusted_count = sum(
            executor.id in active_executor_ids and executor.trusted
            for executor in node.executors
        )
        click.echo(
            f"{node.id}\t{public_name}\t{user_name}\t{admin_name}\t"
            f"{len(node.executors)}\t"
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


@click.command("node-profile-name-set")
@click.argument("node_id", type=click.UUID)
@click.argument("public_name", callback=_validate_public_name)
@with_appcontext
def node_name_set(node_id: uuid.UUID, public_name: str) -> None:
    """Set an administrator name which overrides the owner's saved name."""

    node = database.session.get(Node, node_id, with_for_update=True)
    if node is None:
        raise click.ClickException(f"node does not exist: {node_id}")
    if node.administrator_name_override == public_name:
        click.echo(f"node administrator name override is already set: {node_id}")
        return
    previous_name = node.administrator_name_override
    node.administrator_name_override = public_name
    record_administrative_event(
        "node_public_profile_moderated",
        node.id,
        {
            "action": "name_override_set",
            "previous_name": previous_name,
            "new_name": public_name,
        },
    )
    database.session.commit()
    click.echo(f"set administrator name override for {node.id}: {public_name}")


@click.command("node-profile-name-clear")
@click.argument("node_id", type=click.UUID)
@with_appcontext
def node_name_clear(node_id: uuid.UUID) -> None:
    """Remove the administrator override and reveal the owner's saved name."""

    node = database.session.get(Node, node_id, with_for_update=True)
    if node is None:
        raise click.ClickException(f"node does not exist: {node_id}")
    if node.administrator_name_override is None:
        click.echo(f"node administrator name override is already clear: {node_id}")
        return
    previous_name = node.administrator_name_override
    node.administrator_name_override = None
    record_administrative_event(
        "node_public_profile_moderated",
        node.id,
        {
            "action": "name_override_cleared",
            "previous_name": previous_name,
            "new_name": None,
        },
    )
    database.session.commit()
    click.echo(f"cleared administrator name override for {node.id}")


@click.command("executor-list")
@click.argument("executor_id", required=False, type=click.UUID)
@click.option("--all", "list_all", is_flag=True, help="List campaign executors.")
@click.option(
    "--all-campaigns",
    is_flag=True,
    help="With --all, include every registered executor.",
)
@with_appcontext
def executor_list(
    executor_id: uuid.UUID | None, list_all: bool, all_campaigns: bool
) -> None:
    """Inspect one executor, or explicitly list a campaign-scoped set."""

    if executor_id is None and not list_all:
        raise click.UsageError("provide an EXECUTOR_ID or --all")
    if executor_id is not None and list_all:
        raise click.UsageError("provide an EXECUTOR_ID or --all")
    if all_campaigns and not list_all:
        raise click.UsageError("--all-campaigns requires --all")

    query = select(Executor).order_by(Executor.registered_at, Executor.id)
    if executor_id is not None:
        query = query.where(Executor.id == executor_id)
    elif not all_campaigns:
        campaign = database.session.scalar(
            select(Campaign).where(Campaign.state == "active").limit(1)
        )
        if campaign is None:
            raise click.ClickException("no active campaign exists")
        query = (
            query.join(Assignment, Assignment.executor_id == Executor.id)
            .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
            .where(WorkUnit.campaign_id == campaign.id)
            .distinct()
        )
    executors = database.session.scalars(query).all()
    if executor_id is not None and not executors:
        raise click.ClickException(f"executor does not exist: {executor_id}")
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
