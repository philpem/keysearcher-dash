"""Candidate, diagnostic, completion and validation evidence commands."""

import json
import uuid

import click
from flask import Flask, current_app
from flask.cli import with_appcontext
from sqlalchemy import func, select

from keysearcher_dash.backend_kinds import validate_backend_kind
from keysearcher_dash.command_support import (
    candidate_campaign,
    locked_campaign,
    record_administrative_event,
    terminal_field,
)
from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    CompletionResult,
    DiagnosticResult,
    Executor,
    Node,
    ValidationEvent,
    WorkUnit,
)


def _backend_kind_option(
    _context: click.Context, _parameter: click.Parameter, value: str | None
) -> str | None:
    """Apply worker-protocol backend syntax to administration filters."""

    if value is None:
        return None
    try:
        return validate_backend_kind(value)
    except ValueError as error:
        raise click.BadParameter(str(error)) from error


@click.command("candidate-disclose")
@click.argument("candidate_report_id", type=click.UUID)
@with_appcontext
def candidate_disclose(candidate_report_id: uuid.UUID) -> None:
    """Publish one server-verified candidate on the status dashboard."""

    candidate = database.session.get(
        CandidateReport, candidate_report_id, with_for_update=True
    )
    if candidate is None:
        raise click.ClickException(
            f"candidate report does not exist: {candidate_report_id}"
        )
    candidate_context = candidate_campaign(candidate_report_id)
    if candidate_context is None:
        raise click.ClickException("candidate work unit was removed concurrently")
    _resolved_candidate, campaign = candidate_context
    if candidate.verification_state != "verified":
        raise click.ClickException("only a server-verified candidate can be disclosed")
    if candidate.disclosed_at is not None:
        click.echo(f"candidate already disclosed: {candidate.id}")
        return

    candidate.disclosed_at = current_app.config["TIME_PROVIDER"]()
    record_administrative_event(
        "candidate_disclosed",
        candidate.id,
        {"campaign_id": str(campaign.id)},
    )
    database.session.commit()
    click.echo(f"disclosed candidate {candidate.id}")


@click.command("candidate-list")
@click.option("--campaign", "campaign_slug", required=True)
@click.option(
    "--all-reports",
    is_flag=True,
    help="Include invalid and outside-assignment reports.",
)
@with_appcontext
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
        click.echo("no candidate reports" if all_reports else "no verified candidates")


@click.command("diagnostic-result-list")
@click.option("--executor", "executor_id", type=click.UUID)
@with_appcontext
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
            f"{terminal_field(result.backend_version)}\t"
            f"{terminal_field(result.configuration_fingerprint)}\t"
            f"{result.vector_id}\t"
            f"{result.reported_outcome}\t{candidate}\t"
            f"{str(result.passed).lower()}"
        )


@click.command("assignment-result-list")
@click.option("--campaign", "campaign_slug")
@click.option("--backend", "backend_kind", callback=_backend_kind_option)
@click.option("--backend-version")
@click.option("--fingerprint", "configuration_fingerprint")
@click.option("--accepted-only", is_flag=True)
@with_appcontext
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
            f"{terminal_field(assignment.worker_version)}\t"
            f"{terminal_field(assignment.backend_version)}\t"
            f"{terminal_field(assignment.configuration_fingerprint)}\t"
            f"{assignment.configuration_generation}\t{result.outcome}\t"
            f"{str(result.accepted).lower()}\t"
            f"{result.quarantined_at.isoformat() if result.quarantined_at else '-'}"
        )


@click.command("backend-results-rework")
@click.option("--campaign", "campaign_slug", required=True)
@click.option("--backend", "backend_kind", callback=_backend_kind_option, required=True)
@click.option("--backend-version")
@click.option("--fingerprint", "configuration_fingerprint", required=True)
@click.option(
    "--confirm",
    is_flag=True,
    help="Apply the quarantine after reviewing assignment-result-list output.",
)
@with_appcontext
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
    campaign = locked_campaign(campaign_slug)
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
        result = database.session.get(CompletionResult, result_id, with_for_update=True)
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
                    raise RuntimeError("campaign validated-candidate counter underflow")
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

    record_administrative_event(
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


@click.command("validation-event-list")
@click.option("--campaign", "campaign_slug", required=True)
@with_appcontext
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


def register_evidence_commands(app: Flask) -> None:
    """Register this administration command group."""

    commands = (
        candidate_disclose,
        candidate_list,
        diagnostic_result_list,
        assignment_result_list,
        backend_results_rework,
        validation_event_list,
    )
    for command in commands:
        app.cli.add_command(command)
