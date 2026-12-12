"""Disclosure-safe public campaign status.

Only aggregate progress and nodes with accepted work are shown. Candidate bytes,
credentials, executor details and nodes that merely registered remain private.
"""

from flask import Blueprint, Response, render_template_string
from sqlalchemy import func, select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    Assignment,
    Campaign,
    CandidateReport,
    Node,
    WorkUnit,
)
from keysearcher_dash.reference import reference_verifier

status_blueprint = Blueprint("status", __name__)

_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width">
<title>CMD05 key search</title></head><body><main>
<h1>{{ campaign.display_name }}</h1>
<dl><dt>State</dt><dd>{{ campaign.state }}</dd>
<dt>Validated candidates</dt><dd>{{ campaign.validated_candidates }} / {{ total }}</dd>
<dt>Progress</dt><dd>{{ "%.6f"|format(progress) }}%</dd>
<dt>Verified candidate</dt><dd>{{ "yes (withheld)" if found else "not yet" }}</dd>
<dt>Contributing nodes</dt><dd>{{ contributing_nodes }}</dd></dl>
</main></body></html>"""


@status_blueprint.get("/")
def campaign_status() -> Response | str:
    """Render the active campaign, or the most recently created campaign."""

    campaign = database.session.scalar(
        select(Campaign)
        .order_by((Campaign.state == "active").desc(), Campaign.created_at.desc())
        .limit(1)
    )
    if campaign is None:
        return "No campaign has been configured.", 404
    total = reference_verifier.candidate_count(campaign.first_group, campaign.end_group)
    found = bool(
        database.session.scalar(
            select(func.count(CandidateReport.id))
            .join(Assignment, CandidateReport.assignment_id == Assignment.id)
            .join(WorkUnit, Assignment.work_unit_id == WorkUnit.id)
            .where(
                CandidateReport.verification_state == "verified",
                WorkUnit.campaign_id == campaign.id,
            )
        )
    )
    contributing_nodes = database.session.scalar(
        select(func.count(Node.id)).where(Node.first_accepted_result_at.is_not(None))
    )
    return render_template_string(
        _PAGE,
        campaign=campaign,
        total=total,
        progress=100.0 * campaign.validated_candidates / total,
        found=found,
        contributing_nodes=contributing_nodes,
    )
