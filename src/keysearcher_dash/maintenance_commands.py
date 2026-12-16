"""Administrative audit inspection and lease maintenance commands."""

import click
from flask import Flask, current_app
from flask.cli import with_appcontext
from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    AdministrativeEvent,
)
from keysearcher_dash.protocol_retention import prune_protocol_records
from keysearcher_dash.scheduler import expire_leases


@click.command("administrative-event-list")
@with_appcontext
def administrative_event_list() -> None:
    """List append-only administrator decisions in chronological order."""

    events = database.session.scalars(
        select(AdministrativeEvent).order_by(
            AdministrativeEvent.created_at, AdministrativeEvent.id
        )
    ).all()
    click.echo("created_at\tevent_type\ttarget_id\tdetail")
    for event in events:
        click.echo(
            f"{event.created_at.isoformat()}\t{event.event_type}\t"
            f"{event.target_id}\t{event.detail}"
        )


@click.command("lease-expire")
@with_appcontext
def lease_expire() -> None:
    """Expire overdue assignments for periodic recovery maintenance."""

    expired = expire_leases(database.session, current_app.config["TIME_PROVIDER"]())
    database.session.commit()
    click.echo(f"expired {expired} assignment(s)")


@click.command("protocol-retention-prune")
@with_appcontext
def protocol_retention_prune() -> None:
    """Prune expired idempotency outcomes and coalesced security events."""

    pruned = prune_protocol_records(
        database.session,
        now=current_app.config["TIME_PROVIDER"](),
        idempotency_retention_days=current_app.config["IDEMPOTENCY_RETENTION_DAYS"],
        heartbeat_idempotency_retention_hours=current_app.config[
            "HEARTBEAT_IDEMPOTENCY_RETENTION_HOURS"
        ],
        security_event_retention_days=current_app.config[
            "SECURITY_EVENT_RETENTION_DAYS"
        ],
    )
    database.session.commit()
    click.echo(
        f"pruned {pruned.idempotency_records} idempotency record(s) and "
        f"{pruned.security_events} security event(s)"
    )


def register_maintenance_commands(app: Flask) -> None:
    """Register this administration command group."""

    commands = (
        administrative_event_list,
        lease_expire,
        protocol_retention_prune,
    )
    for command in commands:
        app.cli.add_command(command)
