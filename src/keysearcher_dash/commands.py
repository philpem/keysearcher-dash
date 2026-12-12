"""Small authenticated-by-shell administration surface for early campaigns.

Campaign lifecycle and trust changes remain explicit CLI operations until the
administrator web security boundary is implemented. Commands validate complete
state transitions and commit atomically; operators never need to edit tables.
"""

import json
import secrets
import uuid

import click
from flask import Flask
from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Campaign,
    CampaignShard,
    CandidateReport,
    Executor,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import CANONICAL_GROUP_COUNT, reference_verifier
from keysearcher_dash.schedule import (
    SCHEDULE_VERSION,
    SUPPORTED_ORDERS,
    compile_schedule,
)
from keysearcher_dash.scheduler import expire_leases


def _parse_hex(value: str, byte_count: int, label: str) -> bytes:
    try:
        result = bytes.fromhex(value)
    except ValueError as error:
        raise click.ClickException(f"{label} must be hexadecimal") from error
    if len(result) != byte_count:
        raise click.ClickException(f"{label} must encode exactly {byte_count} bytes")
    return result


def _candidate_campaign(
    report_id: uuid.UUID,
) -> tuple[CandidateReport, Campaign] | None:
    """Resolve a candidate report to the campaign that owns its work unit."""

    return database.session.execute(
        select(CandidateReport, Campaign)
        .join(Assignment, Assignment.id == CandidateReport.assignment_id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .join(Campaign, Campaign.id == WorkUnit.campaign_id)
        .where(CandidateReport.id == report_id)
    ).one_or_none()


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
            _parse_hex(traversal_seed, 32, "traversal seed")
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
            target=_parse_hex(target, 8, "target"),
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
        if campaign.traversal_order == "permuted" and campaign.traversal_seed is None:
            campaign.traversal_seed = secrets.token_bytes(32)
        schedule = compile_schedule(
            campaign.first_group,
            campaign.end_group,
            campaign.shard_candidate_target,
            campaign.traversal_order,
            campaign.traversal_seed,
        )
        campaign.shards.extend(
            CampaignShard(
                order_index=shard.order_index,
                first_group=shard.first_group,
                end_group=shard.end_group,
                candidate_count=shard.candidate_count,
            )
            for shard in schedule.shards
        )
        campaign.schedule_hash = schedule.schedule_hash
        campaign.current_shard_order = 0
        campaign.current_group = schedule.shards[0].first_group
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
        database.session.add(
            AdministrativeEvent(
                event_type="executor_trusted",
                target_id=executor.id,
            )
        )
        database.session.commit()
        click.echo(f"trusted {executor.id}")

    @app.cli.command("campaign-complete")
    @click.argument("slug")
    @click.argument("candidate_report_id", type=click.UUID)
    def campaign_complete(slug: str, candidate_report_id: uuid.UUID) -> None:
        """Stop new allocation after an admin accepts a verified candidate."""

        candidate_context = _candidate_campaign(candidate_report_id)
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
            raise click.ClickException(
                "only an active or paused campaign can be completed"
            )

        campaign.state = "completed"
        campaign.completion_candidate_report_id = candidate.id
        database.session.add(
            AdministrativeEvent(
                event_type="campaign_completed",
                target_id=campaign.id,
                detail=json.dumps(
                    {"candidate_report_id": str(candidate.id)}, sort_keys=True
                ),
            )
        )
        database.session.commit()
        click.echo(f"completed {campaign.id} with candidate report {candidate.id}")

    @app.cli.command("candidate-disclose")
    @click.argument("candidate_report_id", type=click.UUID)
    def candidate_disclose(candidate_report_id: uuid.UUID) -> None:
        """Publish one server-verified candidate on the status dashboard."""

        candidate = database.session.get(
            CandidateReport, candidate_report_id, with_for_update=True
        )
        if candidate is None:
            raise click.ClickException(
                f"candidate report does not exist: {candidate_report_id}"
            )
        candidate_context = _candidate_campaign(candidate_report_id)
        if candidate_context is None:
            raise click.ClickException("candidate work unit was removed concurrently")
        _resolved_candidate, campaign = candidate_context
        if candidate.verification_state != "verified":
            raise click.ClickException(
                "only a server-verified candidate can be disclosed"
            )
        if candidate.disclosed_at is not None:
            click.echo(f"candidate already disclosed: {candidate.id}")
            return

        candidate.disclosed_at = app.config["TIME_PROVIDER"]()
        database.session.add(
            AdministrativeEvent(
                event_type="candidate_disclosed",
                target_id=candidate.id,
                detail=json.dumps({"campaign_id": str(campaign.id)}, sort_keys=True),
            )
        )
        database.session.commit()
        click.echo(f"disclosed candidate {candidate.id}")

    @app.cli.command("candidate-list")
    @click.option("--campaign", "campaign_slug", required=True)
    def candidate_list(campaign_slug: str) -> None:
        """List server-verified candidates for administrative review."""

        campaign_exists = database.session.scalar(
            select(Campaign.id).where(Campaign.slug == campaign_slug)
        )
        if campaign_exists is None:
            raise click.ClickException(f"campaign does not exist: {campaign_slug}")
        candidates = database.session.execute(
            select(CandidateReport)
            .join(Assignment, Assignment.id == CandidateReport.assignment_id)
            .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
            .join(Campaign, Campaign.id == WorkUnit.campaign_id)
            .where(
                Campaign.slug == campaign_slug,
                CandidateReport.verification_state == "verified",
            )
            .order_by(CandidateReport.received_at, CandidateReport.id)
        ).scalars()
        candidate_count = 0
        for candidate in candidates:
            disclosure = (
                candidate.disclosed_at.isoformat()
                if candidate.disclosed_at is not None
                else "withheld"
            )
            click.echo(f"{candidate.id}  {candidate.candidate_key.hex()}  {disclosure}")
            candidate_count += 1
        if candidate_count == 0:
            click.echo("no verified candidates")

    @app.cli.command("node-revoke")
    @click.argument("node_id", type=click.UUID)
    def node_revoke(node_id: uuid.UUID) -> None:
        """Revoke one anonymous node credential and record the decision."""

        node = database.session.get(Node, node_id)
        if node is None:
            raise click.ClickException(f"node does not exist: {node_id}")
        if node.revoked_at is not None:
            raise click.ClickException(f"node is already revoked: {node_id}")
        node.revoked_at = app.config["TIME_PROVIDER"]()
        database.session.add(
            AdministrativeEvent(event_type="node_revoked", target_id=node.id)
        )
        database.session.commit()
        click.echo(f"revoked {node.id}")

    @app.cli.command("lease-expire")
    def lease_expire() -> None:
        """Expire overdue assignments for periodic recovery maintenance."""

        expired = expire_leases(database.session, app.config["TIME_PROVIDER"]())
        database.session.commit()
        click.echo(f"expired {expired} assignment(s)")
