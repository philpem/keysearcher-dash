"""Disclosure-safe public campaign and contributor status.

Only aggregate campaign state and nodes with accepted work are shown. Candidate
bytes, credentials, executor identifiers and nodes that merely registered remain
private. Historical peak concurrency is derived from retained assignment
intervals, which avoids a mutable counter that could drift after recovery.
"""

import datetime as dt
import uuid
from dataclasses import dataclass

from flask import Blueprint, Response, current_app, render_template
from sqlalchemy import distinct, func, or_, select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    CompletionResult,
    Executor,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier

status_blueprint = Blueprint("status", __name__)


@dataclass(frozen=True)
class ContributorStatus:
    """Public, consent-aware statistics for one contributing node."""

    display_name: str
    accepted_assignments: int
    accepted_candidates: int
    last_result_at: dt.datetime


def _redacted_node_id(node_id: uuid.UUID) -> str:
    text = str(node_id)
    return f"{text[:8]}…{text[-4:]}"


def _contributors(campaign_id: uuid.UUID) -> list[ContributorStatus]:
    rows = database.session.execute(
        select(
            Node.id,
            Node.public_name,
            func.count(CompletionResult.id),
            func.sum(CompletionResult.candidates_tested),
            func.max(Assignment.completed_at),
        )
        .join(Executor, Executor.node_id == Node.id)
        .join(Assignment, Assignment.executor_id == Executor.id)
        .join(CompletionResult, CompletionResult.assignment_id == Assignment.id)
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == campaign_id,
            CompletionResult.accepted.is_(True),
        )
        .group_by(Node.id, Node.public_name)
        .order_by(func.sum(CompletionResult.candidates_tested).desc(), Node.id)
    ).all()
    contributors = []
    for row in rows:
        node_id, public_name, assignment_count, candidate_count, completed_at = row
        contributors.append(
            ContributorStatus(
                display_name=public_name or _redacted_node_id(node_id),
                accepted_assignments=assignment_count,
                accepted_candidates=candidate_count,
                last_result_at=completed_at,
            )
        )
    return contributors


@status_blueprint.get("/")
def campaign_status() -> Response | str:
    """Render the active campaign, or the most recently created campaign."""

    campaign = database.session.scalar(
        select(Campaign)
        .where(
            or_(
                Campaign.qualification_pool.is_(False),
                Campaign.state == "active",
            )
        )
        .order_by((Campaign.state == "active").desc(), Campaign.created_at.desc())
        .limit(1)
    )
    if campaign is None:
        return "No campaign has been configured.", 404

    now = current_app.config["TIME_PROVIDER"]()
    total = reference_verifier.candidate_count(campaign.first_group, campaign.end_group)
    verified_candidates = database.session.execute(
        select(CandidateReport.candidate_key, CandidateReport.disclosed_at)
        .join(Assignment, CandidateReport.assignment_id == Assignment.id)
        .join(WorkUnit, Assignment.work_unit_id == WorkUnit.id)
        .where(
            CandidateReport.verification_state == "verified",
            WorkUnit.campaign_id == campaign.id,
        )
        .order_by(CandidateReport.received_at, CandidateReport.id)
    ).all()
    disclosed_candidates = [
        candidate_key.hex()
        for candidate_key, disclosed_at in verified_candidates
        if disclosed_at is not None
    ]
    active_workers = database.session.scalar(
        select(func.count(distinct(Assignment.executor_id)))
        .join(WorkUnit, WorkUnit.id == Assignment.work_unit_id)
        .where(
            WorkUnit.campaign_id == campaign.id,
            Assignment.state == "leased",
            Assignment.lease_expires_at > now,
        )
    )
    contributors = _contributors(campaign.id)
    return render_template(
        "status.html",
        campaign=campaign,
        total=total,
        progress=100.0 * campaign.validated_candidates / total,
        verified_candidate_count=len(verified_candidates),
        disclosed_candidates=disclosed_candidates,
        active_workers=active_workers,
        peak_active_workers=campaign.peak_active_workers,
        contributors=contributors,
    )
