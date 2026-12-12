"""Small authenticated-by-shell administration surface for early campaigns.

Campaign lifecycle and trust changes remain explicit CLI operations until the
administrator web security boundary is implemented. Commands validate complete
state transitions and commit atomically; operators never need to edit tables.
"""

import uuid

import click
from flask import Flask
from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import Campaign, Executor
from keysearcher_dash.reference import CANONICAL_GROUP_COUNT, reference_verifier


def _parse_hex(value: str, byte_count: int, label: str) -> bytes:
    try:
        result = bytes.fromhex(value)
    except ValueError as error:
        raise click.ClickException(f"{label} must be hexadecimal") from error
    if len(result) != byte_count:
        raise click.ClickException(f"{label} must encode exactly {byte_count} bytes")
    return result


def init_commands(app: Flask) -> None:
    """Register campaign and executor administration commands."""

    @app.cli.command("campaign-create")
    @click.option("--slug", required=True)
    @click.option("--name", "display_name", required=True)
    @click.option("--kind", type=click.Choice(["test", "recovery"]), required=True)
    @click.option("--target", required=True, help="Eight-byte CMD05 target in hex.")
    @click.option("--first-group", type=click.IntRange(min=0), required=True)
    @click.option("--end-group", type=click.IntRange(min=1), required=True)
    @click.option("--work-seconds", type=click.IntRange(min=1), default=900)
    def campaign_create(
        slug: str,
        display_name: str,
        kind: str,
        target: str,
        first_group: int,
        end_group: int,
        work_seconds: int,
    ) -> None:
        """Create one sequential draft campaign."""

        if first_group >= end_group or end_group > CANONICAL_GROUP_COUNT:
            raise click.ClickException("campaign fibre range is invalid")
        if database.session.scalar(select(Campaign).where(Campaign.slug == slug)):
            raise click.ClickException(f"campaign slug already exists: {slug}")
        campaign = Campaign(
            slug=slug,
            display_name=display_name,
            kind=kind,
            target=_parse_hex(target, 8, "target"),
            first_group=first_group,
            end_group=end_group,
            current_group=first_group,
            requested_work_seconds=work_seconds,
            traversal_order="sequential",
        )
        database.session.add(campaign)
        database.session.commit()
        click.echo(
            f"created {campaign.id} with "
            f"{reference_verifier.candidate_count(first_group, end_group)} candidates"
        )

    @app.cli.command("campaign-activate")
    @click.argument("slug")
    def campaign_activate(slug: str) -> None:
        """Activate a draft campaign when no other campaign is active."""

        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == slug).with_for_update()
        )
        if campaign is None:
            raise click.ClickException(f"campaign does not exist: {slug}")
        if campaign.state != "draft":
            raise click.ClickException("only a draft campaign can be activated")
        active = database.session.scalar(
            select(Campaign).where(Campaign.state == "active").with_for_update()
        )
        if active is not None:
            raise click.ClickException(f"campaign is already active: {active.slug}")
        campaign.state = "active"
        database.session.commit()
        click.echo(f"activated {campaign.id}")

    @app.cli.command("executor-trust")
    @click.argument("executor_id", type=click.UUID)
    def executor_trust(executor_id: uuid.UUID) -> None:
        """Mark one project-controlled executor as authoritative."""

        executor = database.session.get(Executor, executor_id)
        if executor is None:
            raise click.ClickException(f"executor does not exist: {executor_id}")
        executor.trusted = True
        database.session.commit()
        click.echo(f"trusted {executor.id}")
