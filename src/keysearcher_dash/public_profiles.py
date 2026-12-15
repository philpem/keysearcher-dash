"""Validation and mutation policy for public contributor presentation.

Worker-reported hardware models and owner-edited node profiles are public,
untrusted text. This module defines their bounded representation independently
of HTTP forms, worker JSON and administration commands.
"""

import re
import unicodedata
import uuid

from sqlalchemy.orm import Session

from keysearcher_dash.command_support import record_administrative_event
from keysearcher_dash.models import Node

_HARDWARE_MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._+()@/\-]{0,79}")


def validate_hardware_model(value: object) -> str:
    """Return a bounded product label which cannot carry local identifiers."""

    if not isinstance(value, str) or not _HARDWARE_MODEL_PATTERN.fullmatch(value):
        raise ValueError(
            "hardware_model must be a safe 1 to 80 character product label"
        )
    return value


def _public_text(value: object, field: str, maximum: int) -> str | None:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be text")
    normalized = value.strip()
    if not normalized:
        return None
    if len(normalized) > maximum:
        raise ValueError(f"{field} must contain at most {maximum} characters")
    if any(unicodedata.category(character).startswith("C") for character in normalized):
        raise ValueError(f"{field} must not contain Unicode control characters")
    return normalized


def validate_public_name(value: object) -> str | None:
    """Validate an optional public node name."""

    return _public_text(value, "name", 80)


def validate_public_description(value: object) -> str | None:
    """Validate an optional public node description."""

    return _public_text(value, "description", 240)


def public_node_name(node: Node) -> str | None:
    """Return the moderated public name without destroying owner input."""

    if node.administrator_name_override is not None:
        return node.administrator_name_override
    return node.public_name


def update_public_profile(
    session: Session,
    node_id: uuid.UUID,
    public_name: str | None,
    public_description: str | None,
) -> bool:
    """Update one locked node profile and append an audit event when changed."""

    node = session.get(Node, node_id, with_for_update=True)
    if node is None or node.revoked_at is not None:
        raise LookupError("node is unavailable")
    if (
        node.public_name == public_name
        and node.public_description == public_description
    ):
        return False
    detail = {
        "previous_name": node.public_name,
        "new_name": public_name,
        "previous_description": node.public_description,
        "new_description": public_description,
    }
    node.public_name = public_name
    node.public_description = public_description
    record_administrative_event("node_public_profile_changed", node.id, detail)
    return True
