"""Campaign creation, lifecycle, coverage and completion commands."""

import secrets
import uuid

import click
from flask import Flask
from flask.cli import with_appcontext
from sqlalchemy import func, select

from keysearcher_dash.command_support import (
    candidate_campaign,
    locked_campaign,
    parse_hex,
    record_administrative_event,
    transition_campaign,
)
from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Campaign,
    WorkUnit,
)
from keysearcher_dash.reference import CANONICAL_GROUP_COUNT, reference_verifier
from keysearcher_dash.schedule import (
    SCHEDULE_VERSION,
    SUPPORTED_ORDERS,
    compile_schedule,
)


@click.command("campaign-create")
@click.option("--slug", required=True)
@click.option("--name", "display_name", required=True)
@click.option("--kind", type=click.Choice(["test", "recovery"]), required=True)
@click.option("--target", required=True, help="Eight-byte CMD05 target in hex.")
@click.option("--first-group", type=click.IntRange(min=0), required=True)
@click.option("--end-group", type=click.IntRange(min=1), required=True)
@click.option("--work-seconds", type=click.IntRange(min=1), default=900)
@click.option(
    "--traversal-order",
    type=click.Choice(sorted(SUPPORTED_ORDERS)),
    default="sequential",
)
@click.option(
    "--traversal-seed",
    help="Optional 32-byte hexadecimal seed for permuted traversal.",
)
@click.option(
    "--shard-candidates",
    type=click.IntRange(min=1),
    default=100_000_000_000,
    help="Approximate candidates per immutable traversal shard.",
)
@with_appcontext
def campaign_create(
    slug: str,
    display_name: str,
    kind: str,
    target: str,
    first_group: int,
    end_group: int,
    work_seconds: int,
    traversal_order: str,
    traversal_seed: str | None,
    shard_candidates: int,
) -> None:
    """Create one draft campaign with immutable traversal policy."""

    if first_group >= end_group or end_group > CANONICAL_GROUP_COUNT:
        raise click.ClickException("campaign fibre range is invalid")
    if database.session.scalar(select(Campaign).where(Campaign.slug == slug)):
        raise click.ClickException(f"campaign slug already exists: {slug}")
    seed = (
        parse_hex(traversal_seed, 32, "traversal seed")
        if traversal_seed is not None
        else None
    )
    if traversal_order != "permuted" and seed is not None:
        raise click.ClickException(
            "a traversal seed is valid only for permuted traversal"
        )
    campaign = Campaign(
        slug=slug,
        display_name=display_name,
        kind=kind,
        target=parse_hex(target, 8, "target"),
        first_group=first_group,
        end_group=end_group,
        current_group=first_group,
        requested_work_seconds=work_seconds,
        traversal_order=traversal_order,
        traversal_seed=seed,
        schedule_version=SCHEDULE_VERSION,
        shard_candidate_target=shard_candidates,
    )
    database.session.add(campaign)
    database.session.flush()
    record_administrative_event(
        "campaign_created",
        campaign.id,
        {"slug": campaign.slug, "kind": campaign.kind},
    )
    database.session.commit()
    click.echo(
        f"created {campaign.id} with "
        f"{reference_verifier.candidate_count(first_group, end_group)} candidates"
    )


@click.command("campaign-activate")
@click.argument("slug")
@with_appcontext
def campaign_activate(slug: str) -> None:
    """Activate a draft campaign when no other campaign is active."""

    campaign = database.session.scalar(
        select(Campaign).where(Campaign.slug == slug).with_for_update()
    )
    if campaign is None:
        raise click.ClickException(f"campaign does not exist: {slug}")
    if campaign.state == "active":
        click.echo(f"campaign already active: {campaign.id}")
        return
    if campaign.state != "draft":
        raise click.ClickException("only a draft campaign can be activated")
    active = database.session.scalar(
        select(Campaign).where(Campaign.state == "active").with_for_update()
    )
    if active is not None:
        raise click.ClickException(f"campaign is already active: {active.slug}")
    if campaign.schedule_version != SCHEDULE_VERSION:
        raise click.ClickException(
            "draft uses an obsolete traversal schedule; recreate it before activation"
        )
    if campaign.traversal_order == "permuted" and campaign.traversal_seed is None:
        campaign.traversal_seed = secrets.token_bytes(32)
    schedule = compile_schedule(
        campaign.first_group,
        campaign.end_group,
        campaign.shard_candidate_target,
        campaign.traversal_order,
        campaign.traversal_seed,
    )
    campaign.schedule_hash = schedule.schedule_hash
    campaign.current_shard_order = 0
    first_shard = schedule.shard_at(0)
    if first_shard is None:
        raise RuntimeError("non-empty campaign produced an empty traversal schedule")
    campaign.current_group = first_shard.first_group
    campaign.state = "active"
    record_administrative_event(
        "campaign_activated",
        campaign.id,
        {
            "schedule_hash": schedule.schedule_hash.hex(),
            "schedule_version": campaign.schedule_version,
            "shard_count": schedule.shard_count,
            "traversal_order": campaign.traversal_order,
        },
    )
    database.session.commit()
    click.echo(f"activated {campaign.id}")


@click.command("campaign-list")
@with_appcontext
def campaign_list() -> None:
    """List campaigns and their authoritative coverage counters."""

    campaigns = database.session.scalars(
        select(Campaign).order_by(Campaign.created_at, Campaign.id)
    ).all()
    click.echo(
        "slug\tstate\tkind\tpublic\tallocated_candidates\tvalidated_candidates\t"
        "peak_active_workers\tpeak_search_rate"
    )
    for campaign in campaigns:
        click.echo(
            f"{campaign.slug}\t{campaign.state}\t{campaign.kind}\t"
            f"{str(campaign.publicly_visible).lower()}\t"
            f"{campaign.allocated_candidates}\t"
            f"{campaign.validated_candidates}\t{campaign.peak_active_workers}\t"
            f"{campaign.peak_search_rate}"
        )


@click.command("campaign-status")
@click.argument("slug")
@with_appcontext
def campaign_status(slug: str) -> None:
    """Show immutable policy, cursor and coverage for one campaign."""

    campaign = database.session.scalar(select(Campaign).where(Campaign.slug == slug))
    if campaign is None:
        raise click.ClickException(f"campaign does not exist: {slug}")
    values = {
        "id": campaign.id,
        "slug": campaign.slug,
        "name": campaign.display_name,
        "kind": campaign.kind,
        "state": campaign.state,
        "public": str(campaign.publicly_visible).lower(),
        "target": campaign.target.hex(),
        "first_group": campaign.first_group,
        "end_group": campaign.end_group,
        "traversal_order": campaign.traversal_order,
        "schedule_version": campaign.schedule_version,
        "shard_candidate_target": campaign.shard_candidate_target,
        "schedule_hash": (
            campaign.schedule_hash.hex()
            if campaign.schedule_hash is not None
            else "not-activated"
        ),
        "current_shard_order": campaign.current_shard_order,
        "current_group": campaign.current_group,
        "allocated_candidates": campaign.allocated_candidates,
        "validated_candidates": campaign.validated_candidates,
        "peak_active_workers": campaign.peak_active_workers,
        "peak_search_rate": campaign.peak_search_rate,
        "completion_candidate_report_id": (
            campaign.completion_candidate_report_id or "none"
        ),
    }
    for name, value in values.items():
        click.echo(f"{name}: {value}")


def _set_campaign_visibility(
    slug: str, publicly_visible: bool
) -> tuple[Campaign, bool]:
    """Persist and audit an explicit public-disclosure decision."""

    campaign = locked_campaign(slug)
    if campaign.publicly_visible == publicly_visible:
        state = "public" if publicly_visible else "private"
        click.echo(f"campaign already {state}: {campaign.id}")
        return campaign, False

    campaign.publicly_visible = publicly_visible
    event_type = "campaign_published" if publicly_visible else "campaign_unpublished"
    record_administrative_event(
        event_type,
        campaign.id,
        {"slug": campaign.slug},
    )
    database.session.commit()
    return campaign, True


@click.command("campaign-publish")
@click.argument("slug")
@with_appcontext
def campaign_publish(slug: str) -> None:
    """Approve one campaign for the unauthenticated public dashboard."""

    campaign, changed = _set_campaign_visibility(slug, True)
    if changed:
        click.echo(f"published {campaign.id}")


@click.command("campaign-unpublish")
@click.argument("slug")
@with_appcontext
def campaign_unpublish(slug: str) -> None:
    """Remove one campaign from the unauthenticated public dashboard."""

    campaign, changed = _set_campaign_visibility(slug, False)
    if changed:
        click.echo(f"unpublished {campaign.id}")


@click.command("campaign-pause")
@click.argument("slug")
@with_appcontext
def campaign_pause(slug: str) -> None:
    """Stop new allocation while preserving leases and late evidence."""

    campaign = transition_campaign(slug, {"active"}, "paused", "campaign_paused")
    click.echo(f"paused {campaign.id}")


@click.command("campaign-reconcile-coverage")
@click.argument("slug")
@with_appcontext
def campaign_reconcile_coverage(slug: str) -> None:
    """Repair the aggregate coverage counter from validated work units.

    This is a recovery operation for derived state, not an ordinary campaign
    transition. Requiring allocation to be stopped makes the operator's
    intent explicit; the campaign row lock also serializes late completion
    processing while the authoritative total is calculated and committed.
    """

    campaign = locked_campaign(slug)
    if campaign.state == "active":
        raise click.ClickException("pause the campaign before reconciliation")
    authoritative_total, validated_work_units = database.session.execute(
        select(
            func.coalesce(func.sum(WorkUnit.candidate_count), 0),
            func.count(WorkUnit.id),
        ).where(
            WorkUnit.campaign_id == campaign.id,
            WorkUnit.validated_at.is_not(None),
        )
    ).one()
    authoritative_total = int(authoritative_total)
    if campaign.validated_candidates == authoritative_total:
        click.echo(f"coverage already consistent: {authoritative_total}")
        return

    previous_total = campaign.validated_candidates
    campaign.validated_candidates = authoritative_total
    record_administrative_event(
        "campaign_coverage_reconciled",
        campaign.id,
        {
            "previous_validated_candidates": previous_total,
            "new_validated_candidates": authoritative_total,
            "validated_work_units": validated_work_units,
        },
    )
    database.session.commit()
    click.echo(f"reconciled {campaign.id}: {previous_total} -> {authoritative_total}")


@click.command("campaign-resume")
@click.argument("slug")
@with_appcontext
def campaign_resume(slug: str) -> None:
    """Resume new allocation for one paused campaign."""

    campaign = transition_campaign(slug, {"paused"}, "active", "campaign_resumed")
    click.echo(f"resumed {campaign.id}")


@click.command("campaign-cancel")
@click.argument("slug")
@with_appcontext
def campaign_cancel(slug: str) -> None:
    """Permanently stop new allocation without discarding late evidence."""

    campaign = transition_campaign(
        slug, {"draft", "active", "paused"}, "cancelled", "campaign_cancelled"
    )
    click.echo(f"cancelled {campaign.id}")


@click.command("campaign-complete")
@click.argument("slug")
@click.argument("candidate_report_id", type=click.UUID)
@with_appcontext
def campaign_complete(slug: str, candidate_report_id: uuid.UUID) -> None:
    """Stop new allocation after an admin accepts a verified candidate."""

    candidate_context = candidate_campaign(candidate_report_id)
    if candidate_context is None:
        raise click.ClickException(
            f"candidate report does not exist: {candidate_report_id}"
        )
    candidate, campaign = candidate_context
    # Campaign allocation also takes this lock first. Preserve that global
    # order so an administrative stop cannot deadlock work allocation.
    # Refresh the instance loaded by the ownership query after waiting: a
    # concurrent admin may have completed the campaign while this command
    # was blocked on the row lock.
    campaign = database.session.scalar(
        select(Campaign)
        .where(Campaign.id == campaign.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if campaign is None:
        raise click.ClickException("candidate campaign was removed concurrently")
    if campaign.slug != slug:
        raise click.ClickException(
            f"candidate report does not belong to campaign: {slug}"
        )
    if candidate.verification_state != "verified":
        raise click.ClickException("only a server-verified candidate can complete")
    if campaign.state == "completed":
        if campaign.completion_candidate_report_id == candidate.id:
            click.echo(f"campaign already completed by {candidate.id}")
            return
        raise click.ClickException("campaign was completed by another candidate")
    if campaign.state not in {"active", "paused"}:
        raise click.ClickException("only an active or paused campaign can be completed")

    campaign.state = "completed"
    campaign.completion_candidate_report_id = candidate.id
    record_administrative_event(
        "campaign_completed",
        campaign.id,
        {"candidate_report_id": str(candidate.id)},
    )
    database.session.commit()
    click.echo(f"completed {campaign.id} with candidate report {candidate.id}")


def register_campaign_commands(app: Flask) -> None:
    """Register this administration command group."""

    commands = (
        campaign_create,
        campaign_activate,
        campaign_list,
        campaign_status,
        campaign_publish,
        campaign_unpublish,
        campaign_pause,
        campaign_reconcile_coverage,
        campaign_resume,
        campaign_cancel,
        campaign_complete,
    )
    for command in commands:
        app.cli.add_command(command)
