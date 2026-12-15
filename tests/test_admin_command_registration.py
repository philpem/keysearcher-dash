"""Composition checks for resource-oriented administration commands."""


def test_administration_command_names_are_stable(app) -> None:
    """Preserve the complete operator-facing command surface across modules."""

    expected = {
        "administrative-event-list",
        "assignment-result-list",
        "backend-results-rework",
        "campaign-activate",
        "campaign-cancel",
        "campaign-complete",
        "campaign-create",
        "campaign-list",
        "campaign-pause",
        "campaign-publish",
        "campaign-reconcile-coverage",
        "campaign-resume",
        "campaign-status",
        "campaign-unpublish",
        "candidate-disclose",
        "candidate-list",
        "diagnostic-result-list",
        "executor-list",
        "executor-trust",
        "executor-untrust",
        "lease-expire",
        "node-list",
        "node-profile-name-clear",
        "node-profile-name-set",
        "node-revoke",
        "node-trust",
        "node-untrust",
        "protocol-retention-prune",
        "validation-event-list",
    }

    assert set(app.cli.commands) == expected
