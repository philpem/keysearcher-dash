"""Compose the audited administration command groups."""

from flask import Flask

from keysearcher_dash.campaign_commands import register_campaign_commands
from keysearcher_dash.evidence_commands import register_evidence_commands
from keysearcher_dash.identity_commands import register_identity_commands
from keysearcher_dash.maintenance_commands import register_maintenance_commands


def init_commands(app: Flask) -> None:
    """Register every SSH-authenticated administration command."""

    register_campaign_commands(app)
    register_evidence_commands(app)
    register_identity_commands(app)
    register_maintenance_commands(app)
