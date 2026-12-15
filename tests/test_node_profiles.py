"""Security and validation tests for self-service public node profiles."""

import base64
import uuid

import pytest
from sqlalchemy import select

from keysearcher_dash.database import database
from keysearcher_dash.models import AdministrativeEvent, Base, Node


@pytest.fixture
def profile_app(app):
    """Create an isolated schema for browser profile claim tests."""

    state = app.extensions["keysearcher_database"]
    Base.metadata.create_all(state.engine)
    yield app
    state.sessions.remove()


@pytest.fixture
def profile_client(profile_app):
    return profile_app.test_client()


def _registered_node(client) -> tuple[str, dict[str, str]]:
    node_id = str(uuid.uuid4())
    credential = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    response = client.post(
        "/api/worker/v1/nodes",
        json={"node_id": node_id, "credential": credential},
        headers={"Idempotency-Key": str(uuid.uuid4())},
    )
    assert response.status_code == 201
    return node_id, {"Authorization": f"Bearer {credential}"}


def test_authenticated_worker_claim_is_one_time_and_edits_public_profile(
    profile_app, profile_client
) -> None:
    """The UUID alone cannot edit a profile; one claim establishes the session."""

    node_id, authorization = _registered_node(profile_client)
    assert profile_client.get(f"/nodes/{node_id}/profile").status_code == 404
    assert (
        profile_client.post(f"/api/worker/v1/nodes/{node_id}/profile-claim").status_code
        == 401
    )

    claim = profile_client.post(
        f"/api/worker/v1/nodes/{node_id}/profile-claim", headers=authorization
    )
    assert claim.status_code == 200
    profile_path = claim.json["profile_path"]
    assert str(node_id) in profile_path

    consumed = profile_client.get(profile_path)
    assert consumed.status_code == 303
    assert "token=" not in consumed.headers["Location"]
    assert profile_client.get(profile_path).status_code == 404

    form = profile_client.get(consumed.headers["Location"])
    assert form.status_code == 200
    csrf_token = form.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]
    rejected = profile_client.post(
        f"/nodes/{node_id}/profile",
        data={"csrf_token": "wrong", "public_name": "Attacker"},
    )
    assert rejected.status_code == 400

    saved = profile_client.post(
        f"/nodes/{node_id}/profile",
        data={
            "csrf_token": csrf_token,
            "public_name": "Cambridge GPU",
            "public_description": "An RTX workstation for the project.",
        },
    )
    assert saved.status_code == 303

    with profile_app.app_context():
        node = database.session.get(Node, uuid.UUID(node_id))
        assert node is not None
        assert node.public_name == "Cambridge GPU"
        assert node.public_description == "An RTX workstation for the project."
        event = database.session.scalar(
            select(AdministrativeEvent).where(
                AdministrativeEvent.event_type == "node_public_profile_changed"
            )
        )
        assert event is not None


def test_profile_rejects_control_characters_without_changing_node(
    profile_app, profile_client
) -> None:
    """Public text remains bounded and safe before template auto-escaping."""

    node_id, authorization = _registered_node(profile_client)
    claim = profile_client.post(
        f"/api/worker/v1/nodes/{node_id}/profile-claim", headers=authorization
    )
    redirect_response = profile_client.get(claim.json["profile_path"])
    form = profile_client.get(redirect_response.headers["Location"])
    csrf_token = form.text.split('name="csrf_token" value="', 1)[1].split('"', 1)[0]

    rejected = profile_client.post(
        f"/nodes/{node_id}/profile",
        data={
            "csrf_token": csrf_token,
            "public_name": "Bad\u0007name",
            "public_description": "description",
        },
    )
    assert rejected.status_code == 422
    assert "control characters" in rejected.text

    with profile_app.app_context():
        node = database.session.get(Node, uuid.UUID(node_id))
        assert node is not None
        assert node.public_name is None
