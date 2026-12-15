"""Composition checks for the resource-oriented worker route modules."""


def test_worker_v1_route_map_is_stable(app) -> None:
    """Preserve public paths, methods and endpoint identities across modules."""

    node_path = "/api/worker/v1/nodes/<uuid:node_id>"
    executor_path = f"{node_path}/executors/<uuid:executor_id>"
    assignment_path = f"{node_path}/assignments/<uuid:assignment_id>"
    expected = {
        "/api/worker/v1/nodes": ("worker_api.register_node", {"POST"}),
        node_path: (
            "worker_api.get_node",
            {"GET"},
        ),
        f"{node_path}/profile-claim": (
            "worker_api.create_profile_claim",
            {"POST"},
        ),
        executor_path: (
            "worker_api.register_executor",
            {"PUT"},
        ),
        f"{executor_path}/benchmark": (
            "worker_api.report_benchmark",
            {"POST"},
        ),
        f"{executor_path}/work": (
            "worker_api.request_work",
            {"POST"},
        ),
        f"{executor_path}/diagnostics/<diagnostic_id>": (
            "worker_api.complete_diagnostic",
            {"POST"},
        ),
        f"{assignment_path}/heartbeat": (
            "worker_api.heartbeat",
            {"POST"},
        ),
        f"{assignment_path}/candidates": (
            "worker_api.report_candidate",
            {"POST"},
        ),
        f"{assignment_path}/completion": (
            "worker_api.complete_assignment",
            {"POST"},
        ),
        assignment_path: (
            "worker_api.get_assignment",
            {"GET"},
        ),
    }
    actual = {
        rule.rule: (
            rule.endpoint,
            set(rule.methods) - {"HEAD", "OPTIONS"},
        )
        for rule in app.url_map.iter_rules()
        if rule.endpoint.startswith("worker_api.")
    }

    assert actual == expected
