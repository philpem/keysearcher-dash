"""Shared locking, audit and output safety for administration commands."""

import json
import unicodedata
import uuid

import click
from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import (
    AdministrativeEvent,
    Assignment,
    Campaign,
    CandidateReport,
    WorkUnit,
)


def parse_hex(value: str, byte_count: int, label: str) -> bytes:
    try:
        result = bytes.fromhex(value)
    except ValueError as error:
        raise click.ClickException(f"{label} must be hexadecimal") from error
    if len(result) != byte_count:
        raise click.ClickException(f"{label} must encode exactly {byte_count} bytes")
    return result


def candidate_campaign(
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


def record_administrative_event(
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


def terminal_field(value: str) -> str:
    """Make an untrusted value safe for one field in terminal table output.

    Worker versions and future node names originate outside the administrative
    trust boundary. Replacing Unicode control characters prevents them from
    adding rows, changing columns or emitting terminal escape sequences.
    """

    return "".join(
        character if not unicodedata.category(character).startswith("C") else " "
        for character in value
    )


def locked_campaign(slug: str) -> Campaign:
    """Return a campaign under a row lock or fail with an operator-safe error."""

    campaign = database.session.scalar(
        select(Campaign).where(Campaign.slug == slug).with_for_update()
    )
    if campaign is None:
        raise click.ClickException(f"campaign does not exist: {slug}")
    return campaign


def transition_campaign(
    slug: str,
    permitted_states: set[str],
    new_state: str,
    event_type: str,
) -> Campaign:
    """Apply and audit one ordinary campaign lifecycle transition."""

    campaign = locked_campaign(slug)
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
    record_administrative_event(
        event_type,
        campaign.id,
        {"previous_state": previous_state, "new_state": new_state},
    )
    database.session.commit()
    return campaign
