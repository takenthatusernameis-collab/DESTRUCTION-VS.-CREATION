"""Stable project-registry fixtures for tests that exercise ACTIVE work."""

from copy import deepcopy


def registry_with_active_project(registry):
    """Return a copy with one project projected into ACTIVE state.

    Production registry state is intentionally free to move projects to
    terminal states. Tests of ACTIVE-only lifecycle and execution-claim
    behavior must construct that state locally instead of depending on the
    current canonical registry containing an ACTIVE project.
    """
    candidate = deepcopy(registry)
    if not candidate.get("projects"):
        raise ValueError("an ACTIVE-project fixture requires at least one project")
    project = candidate["projects"][0]
    project["status"] = "ACTIVE"
    project["blocker"] = None
    project["independent_work"] = None
    project["archive_reason"] = None
    return candidate
