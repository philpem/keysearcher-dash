"""Audited, authenticated-by-SSH administration surface.

Campaign lifecycle, trust and candidate disclosure are explicit CLI operations.
Commands validate complete state transitions and commit atomically; inspection
commands expose provenance but never credentials, so operators need no direct
database access.
"""

import json
import secrets
import unicodedata
import uuid

import click
from flask import Flask, current_app
from sqlalchemy import func, select

from keysearcher_dash.backend_kinds import BACKEND_KINDS
from keysearcher_dash.database import database
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Campaign,
    CampaignShard,
    CandidateReport,
    CompletionResult,
    DiagnosticResult,
    Executor,
    Node,
    ValidationEvent,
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


def _record_administrative_event(
    event_type: str,
    target_id: uuid.UUID,
    detail: dict[str, object] | None = None,
) -> None:
    """Append one consistently encoded administrative audit record."""

    database.session.add(
        AdministrativeEvent(
            event_type=event_type,
            target_id=target_id,
            detail=json.dumps(detail or {}, sort_keys=True, separators=(",", ":")),
        )
    )


def _terminal_field(value: str) -> str:
    """Make an untrusted value safe for one field in terminal table output.

    Worker versions and future node names originate outside the administrative
    trust boundary. Replacing Unicode control characters prevents them from
    adding rows, changing columns or emitting terminal escape sequences.
    """

    return "".join(
        character if not unicodedata.category(character).startswith("C") else " "
        for character in value
    )


def _locked_campaign(slug: str) -> Campaign:
    """Return a campaign under a row lock or fail with an operator-safe error."""

    campaign = database.session.scalar(
        select(Campaign).where(Campaign.slug == slug).with_for_update()
    )
    if campaign is None:
        raise click.ClickException(f"campaign does not exist: {slug}")
    return campaign


def _transition_campaign(
    slug: str,
    permitted_states: set[str],
    new_state: str,
    event_type: str,
) -> Campaign:
    """Apply and audit one ordinary campaign lifecycle transition."""

    campaign = _locked_campaign(slug)
    if campaign.state == new_state:
        return campaign
    if campaign.state not in permitted_states:
        permitted = ", ".join(sorted(permitted_states))
        raise click.ClickException(
            f"campaign must be in one of [{permitted}], not {campaign.state}"
        )
    if new_state == "active":
        active = database.session.scalar(
            select(Campaign).where(Campaign.state == "active").with_for_update()
        )
        if active is not None:
            raise click.ClickException(f"campaign is already active: {active.slug}")
    previous_state = campaign.state
    campaign.state = new_state
    _record_administrative_event(
        event_type,
        campaign.id,
        {"previous_state": previous_state, "new_state": new_state},
    )
    database.session.commit()
    return campaign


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
        database.session.flush()
        _record_administrative_event(
            "campaign_created",
            campaign.id,
            {"slug": campaign.slug, "kind": campaign.kind},
        )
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
        _record_administrative_event(
            "campaign_activated",
            campaign.id,
            {"schedule_hash": schedule.schedule_hash.hex()},
        )
        database.session.commit()
        click.echo(f"activated {campaign.id}")

    @app.cli.command("campaign-list")
    def campaign_list() -> None:
        """List campaigns and their authoritative coverage counters."""

        campaigns = database.session.scalars(
            select(Campaign).order_by(Campaign.created_at, Campaign.id)
        ).all()
        click.echo(
            "slug\tstate\tkind\tallocated_candidates\tvalidated_candidates\t"
            "peak_active_workers\tpeak_search_rate"
        )
        for campaign in campaigns:
            click.echo(
                f"{campaign.slug}\t{campaign.state}\t{campaign.kind}\t"
                f"{campaign.allocated_candidates}\t"
                f"{campaign.validated_candidates}\t{campaign.peak_active_workers}\t"
                f"{campaign.peak_search_rate}"
            )

    @app.cli.command("campaign-status")
    @click.argument("slug")
    def campaign_status(slug: str) -> None:
        """Show immutable policy, cursor and coverage for one campaign."""

        campaign = database.session.scalar(
            select(Campaign).where(Campaign.slug == slug)
        )
        if campaign is None:
            raise click.ClickException(f"campaign does not exist: {slug}")
        values = {
            "id": campaign.id,
            "slug": campaign.slug,
            "name": campaign.display_name,
            "kind": campaign.kind,
            "state": campaign.state,
            "target": campaign.target.hex(),
            "first_group": campaign.first_group,
            "end_group": campaign.end_group,
            "traversal_order": campaign.traversal_order,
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

    @app.cli.command("campaign-pause")
    @click.argument("slug")
    def campaign_pause(slug: str) -> None:
        """Stop new allocation while preserving leases and late evidence."""

        campaign = _transition_campaign(slug, {"active"}, "paused", "campaign_paused")
        click.echo(f"paused {campaign.id}")

    @app.cli.command("campaign-reconcile-coverage")
    @click.argument("slug")
    def campaign_reconcile_coverage(slug: str) -> None:
        """Repair the aggregate coverage counter from validated work units.

        This is a recovery operation for derived state, not an ordinary campaign
        transition. Requiring allocation to be stopped makes the operator's
        intent explicit; the campaign row lock also serializes late completion
        processing while the authoritative total is calculated and committed.
        """

        campaign = _locked_campaign(slug)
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
        _record_administrative_event(
            "campaign_coverage_reconciled",
            campaign.id,
            {
                "previous_validated_candidates": previous_total,
                "new_validated_candidates": authoritative_total,
                "validated_work_units": validated_work_units,
            },
        )
        database.session.commit()
        click.echo(
            f"reconciled {campaign.id}: {previous_total} -> {authoritative_total}"
        )

    @app.cli.command("campaign-resume")
    @click.argument("slug")
    def campaign_resume(slug: str) -> None:
        """Resume new allocation for one paused campaign."""

        campaign = _transition_campaign(slug, {"paused"}, "active", "campaign_resumed")
        click.echo(f"resumed {campaign.id}")

    @app.cli.command("campaign-cancel")
    @click.argument("slug")
    def campaign_cancel(slug: str) -> None:
        """Permanently stop new allocation without discarding late evidence."""

        campaign = _transition_campaign(
            slug, {"draft", "active", "paused"}, "cancelled", "campaign_cancelled"
        )
        click.echo(f"cancelled {campaign.id}")

    @app.cli.command("executor-trust")
    @click.argument("executor_id", type=click.UUID)
    def executor_trust(executor_id: uuid.UUID) -> None:
        """Mark one project-controlled executor as authoritative."""

        executor = database.session.get(Executor, executor_id, with_for_update=True)
        if executor is None:
            raise click.ClickException(f"executor does not exist: {executor_id}")
        if executor.trusted:
            click.echo(f"executor already trusted: {executor.id}")
            return
        executor.trusted = True
        _record_administrative_event("executor_trusted", executor.id)
        database.session.commit()
        click.echo(f"trusted {executor.id}")

    @app.cli.command("executor-untrust")
    @click.argument("executor_id", type=click.UUID)
    def executor_untrust(executor_id: uuid.UUID) -> None:
        """Remove authoritative status from one controlled executor."""

        executor = database.session.get(Executor, executor_id, with_for_update=True)
        if executor is None:
            raise click.ClickException(f"executor does not exist: {executor_id}")
        if not executor.trusted:
            click.echo(f"executor already untrusted: {executor.id}")
            return
        executor.trusted = False
        _record_administrative_event("executor_untrusted", executor.id)
        database.session.commit()
        click.echo(f"untrusted {executor.id}")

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
        _record_administrative_event(
            "campaign_completed",
            campaign.id,
            {"candidate_report_id": str(candidate.id)},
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
        _record_administrative_event(
            "candidate_disclosed",
            candidate.id,
            {"campaign_id": str(campaign.id)},
        )
        database.session.commit()
        click.echo(f"disclosed candidate {candidate.id}")

    @app.cli.command("candidate-list")
    @click.option("--campaign", "campaign_slug", required=True)
    @click.option(
        "--all-reports",
        is_flag=True,
        help="Include invalid and outside-assignment reports.",
    )
    def candidate_list(campaign_slug: str, all_reports: bool) -> None:
        """List candidate evidence with its node and executor provenance."""

        campaign_exists = database.session.scalar(
            select(Campaign.id).where(Campaign.slug == campaign_slug)
        )
        if campaign_exists is None:
            raise click.ClickException(f"campaign does not exist: {campaign_slug}")
        query = (
            select(CandidateReport, Node.id, Executor.id)
            .join(Assignment, Assignment.id == CandidateReport.assignment_id)
            .join(Executor, Executor.id == Assignment.executor_id)
            .join(Node, Node.id == Executor.node_id)
            .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
            .join(Campaign, Campaign.id == WorkUnit.campaign_id)
            .where(Campaign.slug == campaign_slug)
            .order_by(CandidateReport.received_at, CandidateReport.id)
        )
        if not all_reports:
            query = query.where(CandidateReport.verification_state == "verified")
        candidates = database.session.execute(query).all()
        click.echo(
            "report_id\tcandidate\tverification\tdisclosure\tnode_id\t"
            "executor_id\treceived_at"
        )
        candidate_count = 0
        for candidate, node_id, executor_id in candidates:
            disclosure = (
                candidate.disclosed_at.isoformat()
                if candidate.disclosed_at is not None
                else "withheld"
            )
            click.echo(
                f"{candidate.id}\t{candidate.candidate_key.hex()}\t"
                f"{candidate.verification_state}\t{disclosure}\t{node_id}\t"
                f"{executor_id}\t{candidate.received_at.isoformat()}"
            )
            candidate_count += 1
        if candidate_count == 0:
            click.echo(
                "no candidate reports" if all_reports else "no verified candidates"
            )

    @app.cli.command("node-list")
    def node_list() -> None:
        """List node identity and contribution state without credentials."""

        nodes = database.session.scalars(
            select(Node).order_by(Node.registered_at, Node.id)
        ).all()
        click.echo(
            "node_id\tpublic_name\tregistered_at\trevoked_at\tfirst_accepted_result_at"
        )
        for node in nodes:
            accepted_at = (
                node.first_accepted_result_at.isoformat()
                if node.first_accepted_result_at
                else "-"
            )
            public_name = _terminal_field(node.public_name) if node.public_name else "-"
            click.echo(
                f"{node.id}\t{public_name}\t"
                f"{node.registered_at.isoformat()}\t"
                f"{node.revoked_at.isoformat() if node.revoked_at else '-'}\t"
                f"{accepted_at}"
            )

    @app.cli.command("executor-list")
    @click.option("--node", "node_id", type=click.UUID)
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
                f"{_terminal_field(executor.worker_version)}\t"
                f"{_terminal_field(executor.backend_version)}\t"
                f"{_terminal_field(executor.configuration_fingerprint)}\t"
                f"{executor.measured_rate or '-'}\t"
                f"{executor.configuration_generation}\t"
                f"{str(executor.trusted).lower()}\t{executor.last_seen_at.isoformat()}"
            )

    @app.cli.command("diagnostic-result-list")
    @click.option("--executor", "executor_id", type=click.UUID)
    def diagnostic_result_list(executor_id: uuid.UUID | None) -> None:
        """List immutable backend health-check evidence."""

        query = select(DiagnosticResult).order_by(
            DiagnosticResult.completed_at, DiagnosticResult.id
        )
        if executor_id is not None:
            query = query.where(DiagnosticResult.executor_id == executor_id)
        results = database.session.scalars(query).all()
        click.echo(
            "completed_at\texecutor_id\tgeneration\tbackend_version\t"
            "configuration_fingerprint\tdiagnostic_id\toutcome\tcandidate\tpassed"
        )
        for result in results:
            candidate = (
                result.reported_candidate.hex()
                if result.reported_candidate is not None
                else "-"
            )
            click.echo(
                f"{result.completed_at.isoformat()}\t{result.executor_id}\t"
                f"{result.configuration_generation}\t"
                f"{_terminal_field(result.backend_version)}\t"
                f"{_terminal_field(result.configuration_fingerprint)}\t"
                f"{result.vector_id}\t"
                f"{result.reported_outcome}\t{candidate}\t"
                f"{str(result.passed).lower()}"
            )

    @app.cli.command("assignment-result-list")
    @click.option("--campaign", "campaign_slug")
    @click.option("--backend", "backend_kind", type=click.Choice(BACKEND_KINDS))
    @click.option("--backend-version")
    @click.option("--fingerprint", "configuration_fingerprint")
    @click.option("--accepted-only", is_flag=True)
    def assignment_result_list(
        campaign_slug: str | None,
        backend_kind: str | None,
        backend_version: str | None,
        configuration_fingerprint: str | None,
        accepted_only: bool,
    ) -> None:
        """List immutable completion provenance using exact optional filters."""

        query = (
            select(CompletionResult, Assignment, WorkUnit, Executor)
            .join(Assignment, Assignment.id == CompletionResult.assignment_id)
            .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
            .join(Executor, Executor.id == Assignment.executor_id)
            .join(Campaign, Campaign.id == WorkUnit.campaign_id)
            .order_by(CompletionResult.received_at, CompletionResult.id)
        )
        if campaign_slug is not None:
            query = query.where(Campaign.slug == campaign_slug)
        if backend_kind is not None:
            query = query.where(Assignment.backend_kind == backend_kind)
        if backend_version is not None:
            query = query.where(Assignment.backend_version == backend_version)
        if configuration_fingerprint is not None:
            query = query.where(
                Assignment.configuration_fingerprint == configuration_fingerprint
            )
        if accepted_only:
            query = query.where(CompletionResult.accepted.is_(True))

        click.echo(
            "received_at\tcompletion_id\tassignment_id\twork_unit_id\t"
            "node_id\texecutor_id\tbackend\tworker_version\tbackend_version\t"
            "configuration_fingerprint\tgeneration\toutcome\taccepted\t"
            "quarantined_at"
        )
        for result, assignment, work_unit, executor in database.session.execute(
            query
        ).all():
            click.echo(
                f"{result.received_at.isoformat()}\t{result.id}\t"
                f"{assignment.id}\t{work_unit.id}\t{executor.node_id}\t"
                f"{executor.id}\t{assignment.backend_kind}\t"
                f"{_terminal_field(assignment.worker_version)}\t"
                f"{_terminal_field(assignment.backend_version)}\t"
                f"{_terminal_field(assignment.configuration_fingerprint)}\t"
                f"{assignment.configuration_generation}\t{result.outcome}\t"
                f"{str(result.accepted).lower()}\t"
                f"{result.quarantined_at.isoformat() if result.quarantined_at else '-'}"
            )

    @app.cli.command("backend-results-rework")
    @click.option("--campaign", "campaign_slug", required=True)
    @click.option(
        "--backend", "backend_kind", type=click.Choice(BACKEND_KINDS), required=True
    )
    @click.option("--backend-version")
    @click.option("--fingerprint", "configuration_fingerprint", required=True)
    @click.option(
        "--confirm",
        is_flag=True,
        help="Apply the quarantine after reviewing assignment-result-list output.",
    )
    def backend_results_rework(
        campaign_slug: str,
        backend_kind: str,
        backend_version: str | None,
        configuration_fingerprint: str,
        confirm: bool,
    ) -> None:
        """Quarantine accepted results from one claimed backend configuration.

        Work units which lose their last independent accepted result become
        disputed and are therefore issued only to a trusted executor. This is
        an operator response to a backend defect, not evidence of dishonesty;
        node reputation is deliberately unchanged.
        """

        if not confirm:
            raise click.ClickException(
                "review assignment-result-list, then repeat with --confirm"
            )
        campaign = _locked_campaign(campaign_slug)
        if campaign.state != "paused":
            raise click.ClickException("pause the campaign before requesting rework")

        query = (
            select(CompletionResult.id)
            .join(Assignment, Assignment.id == CompletionResult.assignment_id)
            .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
            .where(
                WorkUnit.campaign_id == campaign.id,
                Assignment.backend_kind == backend_kind,
                Assignment.configuration_fingerprint == configuration_fingerprint,
                CompletionResult.accepted.is_(True),
                CompletionResult.quarantined_at.is_(None),
            )
            .order_by(CompletionResult.received_at, CompletionResult.id)
        )
        if backend_version is not None:
            query = query.where(Assignment.backend_version == backend_version)
        result_ids = list(database.session.scalars(query))
        if not result_ids:
            click.echo("no accepted results match the requested backend configuration")
            return
        now = current_app.config["TIME_PROVIDER"]()
        disputed_work_units = 0
        retained_work_units = 0
        for result_id in result_ids:
            result = database.session.get(
                CompletionResult, result_id, with_for_update=True
            )
            if result is None or not result.accepted:
                continue
            work_unit = database.session.get(
                WorkUnit, result.assignment.work_unit_id, with_for_update=True
            )
            if work_unit is None:
                raise RuntimeError("completion work unit disappeared during rework")
            previous_state = work_unit.validation_state
            result.accepted = False
            result.quarantined_at = now
            remaining = database.session.scalar(
                select(func.count(CompletionResult.id))
                .join(Assignment, Assignment.id == CompletionResult.assignment_id)
                .where(
                    Assignment.work_unit_id == work_unit.id,
                    CompletionResult.id != result.id,
                    CompletionResult.accepted.is_(True),
                    CompletionResult.quarantined_at.is_(None),
                )
            )
            if not remaining:
                if work_unit.validated_at is not None:
                    if campaign.validated_candidates < work_unit.candidate_count:
                        raise RuntimeError(
                            "campaign validated-candidate counter underflow"
                        )
                    campaign.validated_candidates -= work_unit.candidate_count
                    work_unit.validated_at = None
                work_unit.validation_state = "disputed"
                disputed_work_units += 1
            else:
                retained_work_units += 1
            database.session.add(
                ValidationEvent(
                    work_unit_id=work_unit.id,
                    completion_result_id=result.id,
                    reputation_profile_id=None,
                    event_type="administrative_rework",
                    previous_state=previous_state,
                    new_state=work_unit.validation_state,
                    detail=json.dumps(
                        {
                            "backend_kind": backend_kind,
                            "backend_version": backend_version,
                            "configuration_fingerprint": configuration_fingerprint,
                        },
                        sort_keys=True,
                        separators=(",", ":"),
                    ),
                    created_at=now,
                )
            )

        _record_administrative_event(
            "backend_results_rework_requested",
            campaign.id,
            {
                "backend_kind": backend_kind,
                "backend_version": backend_version,
                "configuration_fingerprint": configuration_fingerprint,
                "quarantined_results": len(result_ids),
                "disputed_work_units": disputed_work_units,
                "retained_work_units": retained_work_units,
            },
        )
        database.session.commit()
        click.echo(
            f"quarantined {len(result_ids)} result(s); "
            f"{disputed_work_units} work unit(s) require trusted rework; "
            f"{retained_work_units} retain independent accepted evidence"
        )

    @app.cli.command("administrative-event-list")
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

    @app.cli.command("validation-event-list")
    @click.option("--campaign", "campaign_slug", required=True)
    def validation_event_list(campaign_slug: str) -> None:
        """List integrity-policy decisions for one campaign."""

        campaign_exists = database.session.scalar(
            select(Campaign.id).where(Campaign.slug == campaign_slug)
        )
        if campaign_exists is None:
            raise click.ClickException(f"campaign does not exist: {campaign_slug}")
        events = database.session.scalars(
            select(ValidationEvent)
            .join(WorkUnit, WorkUnit.id == ValidationEvent.work_unit_id)
            .join(Campaign, Campaign.id == WorkUnit.campaign_id)
            .where(Campaign.slug == campaign_slug)
            .order_by(ValidationEvent.created_at, ValidationEvent.id)
        ).all()
        click.echo(
            "created_at\tevent_type\twork_unit_id\tprevious_state\tnew_state\tdetail"
        )
        for event in events:
            click.echo(
                f"{event.created_at.isoformat()}\t{event.event_type}\t"
                f"{event.work_unit_id}\t{event.previous_state}\t"
                f"{event.new_state}\t{event.detail}"
            )

    @app.cli.command("node-revoke")
    @click.argument("node_id", type=click.UUID)
    def node_revoke(node_id: uuid.UUID) -> None:
        """Revoke one anonymous node credential and record the decision."""

        node = database.session.get(Node, node_id, with_for_update=True)
        if node is None:
            raise click.ClickException(f"node does not exist: {node_id}")
        if node.revoked_at is not None:
            click.echo(f"node is already revoked: {node_id}")
            return
        node.revoked_at = app.config["TIME_PROVIDER"]()
        _record_administrative_event("node_revoked", node.id)
        database.session.commit()
        click.echo(f"revoked {node.id}")

    @app.cli.command("lease-expire")
    def lease_expire() -> None:
        """Expire overdue assignments for periodic recovery maintenance."""

        expired = expire_leases(database.session, app.config["TIME_PROVIDER"]())
        database.session.commit()
        click.echo(f"expired {expired} assignment(s)")
