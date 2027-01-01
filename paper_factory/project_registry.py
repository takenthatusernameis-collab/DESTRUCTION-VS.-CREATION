"""Validated project lifecycle transitions and deterministic read-only dispatch.

This module deliberately does not persist registry changes or start work. Callers
must persist a returned transition through a separate conflict-safe writer, and
must execute a selected action only through an explicitly authorized runner.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
import math
import re
from typing import Any, Mapping

PROJECT_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]{3}$")
RFC3339_UTC_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)
STATUSES = {
    "PROPOSED", "READY", "ACTIVE", "BLOCKED",
    "VALIDATING", "COMPLETED", "ARCHIVED",
}
PROJECT_TYPES = {
    "research", "data-acquisition", "strategy-validation",
    "accounting-paper-execution", "infrastructure-reliability",
    "independent-validation", "documentation-integration",
}
RISK_LEVELS = {"low", "medium", "high", "critical"}
PRIORITIES = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
REQUIRED_PROJECT_FIELDS = {
    "project_id", "title", "objective", "created_at_utc", "updated_at_utc",
    "status", "priority", "project_type", "parent_project_id", "dependencies",
    "next_action", "acceptance_criteria", "last_progress_at_utc",
    "last_execution_id", "owner_role", "branch", "evidence_paths",
    "risk_level", "resource_budget", "archive_reason", "blocker", "independent_work",
}
ALLOWED_TRANSITIONS = {
    "PROPOSED": frozenset({"READY", "ARCHIVED"}),
    "READY": frozenset({"ACTIVE", "BLOCKED", "ARCHIVED"}),
    "ACTIVE": frozenset({"BLOCKED", "VALIDATING", "COMPLETED", "ARCHIVED"}),
    "BLOCKED": frozenset({"READY", "ACTIVE", "ARCHIVED"}),
    "VALIDATING": frozenset({"ACTIVE", "BLOCKED", "COMPLETED"}),
    "COMPLETED": frozenset({"ARCHIVED"}),
    "ARCHIVED": frozenset(),
}


class RegistryValidationError(ValueError):
    """Raised when a registry violates its structural or graph contract."""


class InvalidTransitionError(ValueError):
    """Raised when a requested lifecycle transition is not permitted."""


def _utc(value: Any, field: str) -> datetime:
    if type(value) is not str or RFC3339_UTC_TIMESTAMP_RE.fullmatch(value) is None:
        raise RegistryValidationError(
            f"{field} must be a UTC RFC 3339 timestamp ending in Z"
        )
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise RegistryValidationError(f"{field} is not a valid RFC 3339 timestamp") from exc
    if parsed.utcoffset() != timedelta(0):
        raise RegistryValidationError(f"{field} must be normalized to UTC")
    return parsed


def _assert_acyclic(graph: Mapping[str, list[str]], label: str) -> None:
    """Reject cycles without relying on Python's bounded call-stack depth."""
    visiting: set[str] = set()
    visited: set[str] = set()

    for root in graph:
        if root in visited:
            continue
        visiting.add(root)
        stack = [(root, iter(graph[root]))]
        while stack:
            node, neighbors = stack[-1]
            try:
                neighbor = next(neighbors)
            except StopIteration:
                stack.pop()
                visiting.remove(node)
                visited.add(node)
                continue
            if neighbor in visiting:
                raise RegistryValidationError(f"{label} cycle detected at {neighbor}")
            if neighbor in visited:
                continue
            visiting.add(neighbor)
            stack.append((neighbor, iter(graph[neighbor])))


def validate_registry(registry: Mapping[str, Any]) -> None:
    """Validate registry structure, references, timestamps and graph integrity."""
    if type(registry) is not dict:
        raise RegistryValidationError("registry must be an object")
    if set(registry) != {"schema_version", "generated_at_utc", "projects"}:
        raise RegistryValidationError("registry has missing or unexpected root fields")
    schema_version = registry["schema_version"]
    if type(schema_version) is not int or schema_version != 1:
        raise RegistryValidationError("unsupported registry schema_version")
    generated = _utc(registry["generated_at_utc"], "generated_at_utc")
    projects = registry["projects"]
    if type(projects) is not list or not projects:
        raise RegistryValidationError("projects must be a non-empty array")

    by_id: dict[str, Mapping[str, Any]] = {}
    dependency_graph: dict[str, list[str]] = {}
    parent_graph: dict[str, list[str]] = {}
    for index, project in enumerate(projects):
        prefix = f"projects[{index}]"
        if type(project) is not dict or set(project) != REQUIRED_PROJECT_FIELDS:
            raise RegistryValidationError(f"{prefix} has missing or unexpected fields")
        project_id = project["project_id"]
        if type(project_id) is not str or not PROJECT_ID_RE.fullmatch(project_id):
            raise RegistryValidationError(f"{prefix}.project_id is invalid")
        if project_id in by_id:
            raise RegistryValidationError(f"duplicate project_id: {project_id}")
        by_id[project_id] = project

        for field in ("title", "objective", "next_action", "last_execution_id", "owner_role"):
            if type(project[field]) is not str or not project[field].strip():
                raise RegistryValidationError(f"{prefix}.{field} must be non-empty")
        if type(project["status"]) is not str or project["status"] not in STATUSES:
            raise RegistryValidationError(f"{prefix}.status is invalid")
        if type(project["priority"]) is not str or project["priority"] not in PRIORITIES:
            raise RegistryValidationError(f"{prefix}.priority is invalid")
        if type(project["project_type"]) is not str or project["project_type"] not in PROJECT_TYPES:
            raise RegistryValidationError(f"{prefix}.project_type is invalid")
        branch = project["branch"]
        if branch is not None and (type(branch) is not str or not branch.strip()):
            raise RegistryValidationError(f"{prefix}.branch must be a non-empty string or null")
        if type(project["risk_level"]) is not str or project["risk_level"] not in RISK_LEVELS:
            raise RegistryValidationError(f"{prefix}.risk_level is invalid")
        for field in ("created_at_utc", "updated_at_utc", "last_progress_at_utc"):
            _utc(project[field], f"{prefix}.{field}")
        created = _utc(project["created_at_utc"], f"{prefix}.created_at_utc")
        updated = _utc(project["updated_at_utc"], f"{prefix}.updated_at_utc")
        progress = _utc(project["last_progress_at_utc"], f"{prefix}.last_progress_at_utc")
        if project_id[:15] != created.strftime("%Y%m%d-%H%M%S"):
            raise RegistryValidationError(f"{prefix}.project_id does not match creation time")
        if not created <= progress <= updated <= generated:
            raise RegistryValidationError(f"{prefix} timestamps are not monotonic")

        dependencies = project["dependencies"]
        if type(dependencies) is not list:
            raise RegistryValidationError(f"{prefix}.dependencies must be an array")
        if not all(type(item) is str for item in dependencies):
            raise RegistryValidationError(f"{prefix}.dependencies contains a non-string ID")
        if len(dependencies) != len(set(dependencies)):
            raise RegistryValidationError(f"{prefix}.dependencies must be unique")
        dependency_graph[project_id] = dependencies

        parent = project["parent_project_id"]
        if parent is not None and type(parent) is not str:
            raise RegistryValidationError(f"{prefix}.parent_project_id must be an ID or null")
        parent_graph[project_id] = [] if parent is None else [parent]

        for field in ("acceptance_criteria", "evidence_paths"):
            values = project[field]
            if type(values) is not list or not values:
                raise RegistryValidationError(f"{prefix}.{field} must be a non-empty array")
            if not all(type(item) is str and item.strip() for item in values):
                raise RegistryValidationError(f"{prefix}.{field} contains an empty/non-string value")
        if len(project["evidence_paths"]) != len(set(project["evidence_paths"])):
            raise RegistryValidationError(f"{prefix}.evidence_paths must be unique")
        resource_budget = project["resource_budget"]
        if type(resource_budget) is not dict:
            raise RegistryValidationError(f"{prefix}.resource_budget must be an object")
        for budget_key, budget_value in resource_budget.items():
            if type(budget_key) is not str or not budget_key.strip():
                raise RegistryValidationError(
                    f"{prefix}.resource_budget contains an empty/non-string key"
                )
            if type(budget_value) is bool:
                raise RegistryValidationError(
                    f"{prefix}.resource_budget[{budget_key!r}] must not be boolean"
                )
            if type(budget_value) is int:
                if budget_value < 0:
                    raise RegistryValidationError(
                        f"{prefix}.resource_budget[{budget_key!r}] cannot be negative"
                    )
            elif type(budget_value) is float:
                if not math.isfinite(budget_value) or budget_value < 0:
                    raise RegistryValidationError(
                        f"{prefix}.resource_budget[{budget_key!r}] must be finite and non-negative"
                    )
            elif type(budget_value) is str:
                if not budget_value.strip():
                    raise RegistryValidationError(
                        f"{prefix}.resource_budget[{budget_key!r}] cannot be blank"
                    )
            else:
                raise RegistryValidationError(
                    f"{prefix}.resource_budget[{budget_key!r}] must be a non-negative number or non-empty string"
                )

        status = project["status"]
        if status == "BLOCKED":
            if not all(type(project[field]) is str and project[field].strip()
                       for field in ("blocker", "independent_work")):
                raise RegistryValidationError(f"{prefix} blocked state needs blocker and independent_work")
        elif project["blocker"] is not None or project["independent_work"] is not None:
            raise RegistryValidationError(f"{prefix} non-blocked state cannot retain blocker fields")
        if status == "ARCHIVED":
            if type(project["archive_reason"]) is not str or not project["archive_reason"].strip():
                raise RegistryValidationError(f"{prefix} archived state needs archive_reason")
        elif project["archive_reason"] is not None:
            raise RegistryValidationError(f"{prefix} non-archived state cannot retain archive_reason")

    known = set(by_id)
    for project_id, dependencies in dependency_graph.items():
        if project_id in dependencies or not set(dependencies).issubset(known):
            raise RegistryValidationError(f"{project_id} has a self or unresolved dependency")
    for project_id, parents in parent_graph.items():
        if parents and (parents[0] == project_id or parents[0] not in known):
            raise RegistryValidationError(f"{project_id} has a self or unresolved parent")
    _assert_acyclic(dependency_graph, "dependency")
    _assert_acyclic(parent_graph, "parent")


def transition_project(
    registry: Mapping[str, Any],
    project_id: str,
    new_status: str,
    *,
    at_utc: str,
    blocker: str | None = None,
    independent_work: str | None = None,
    archive_reason: str | None = None,
) -> dict[str, Any]:
    """Return a validated copy with one permitted project transition applied."""
    validate_registry(registry)
    if type(project_id) is not str or type(new_status) is not str:
        raise InvalidTransitionError("project_id and new_status must be built-in strings")
    if new_status not in STATUSES:
        raise InvalidTransitionError(f"unknown status: {new_status}")
    updated = deepcopy(dict(registry))
    target = next((p for p in updated["projects"] if p["project_id"] == project_id), None)
    if target is None:
        raise KeyError(project_id)
    old_status = target["status"]
    if new_status not in ALLOWED_TRANSITIONS[old_status]:
        raise InvalidTransitionError(f"transition {old_status} -> {new_status} is not allowed")

    timestamp = _utc(at_utc, "at_utc")
    generated = _utc(updated["generated_at_utc"], "generated_at_utc")
    created = _utc(target["created_at_utc"], "created_at_utc")
    previous_updated = _utc(target["updated_at_utc"], "updated_at_utc")
    if timestamp < created or timestamp <= previous_updated:
        raise InvalidTransitionError(
            "transition timestamp must advance beyond project creation/update"
        )
    if timestamp > generated:
        updated["generated_at_utc"] = at_utc

    target["status"] = new_status
    target["updated_at_utc"] = at_utc
    target["blocker"] = blocker if new_status == "BLOCKED" else None
    target["independent_work"] = independent_work if new_status == "BLOCKED" else None
    target["archive_reason"] = archive_reason if new_status == "ARCHIVED" else None
    if new_status == "BLOCKED" and not (
        type(blocker) is str and blocker.strip()
        and type(independent_work) is str and independent_work.strip()
    ):
        raise InvalidTransitionError("BLOCKED transition requires blocker and independent_work")
    if new_status == "ARCHIVED" and not (
        type(archive_reason) is str and archive_reason.strip()
    ):
        raise InvalidTransitionError("ARCHIVED transition requires archive_reason")
    validate_registry(updated)
    return updated


def select_next_project(
    registry: Mapping[str, Any],
    *,
    max_active_projects: int = 4,
) -> dict[str, str] | None:
    """Select one eligible task without mutating registry state or starting work.

    Only ACTIVE and READY projects are candidates. Dependencies must be
    COMPLETED (ARCHIVED is not treated as successful completion). Existing
    ACTIVE work is preferred over admitting new READY work.
    """
    validate_registry(registry)
    if type(max_active_projects) is not int or max_active_projects < 1:
        raise ValueError("max_active_projects must be a positive integer")
    projects = registry["projects"]
    by_id = {project["project_id"]: project for project in projects}
    active_count = sum(project["status"] in {"ACTIVE", "VALIDATING"} for project in projects)
    candidates = []
    for project in projects:
        status = project["status"]
        if status not in {"ACTIVE", "READY"}:
            continue
        if status == "READY" and active_count >= max_active_projects:
            continue
        if any(by_id[dependency]["status"] != "COMPLETED" for dependency in project["dependencies"]):
            continue
        candidates.append(project)
    if not candidates:
        return None
    candidates.sort(key=lambda project: (
        0 if project["status"] == "ACTIVE" else 1,
        PRIORITIES[project["priority"]],
        _utc(project["last_progress_at_utc"], "last_progress_at_utc"),
        project["project_id"],
    ))
    selected = candidates[0]
    return {
        "project_id": selected["project_id"],
        "title": selected["title"],
        "status": selected["status"],
        "priority": selected["priority"],
        "action": selected["next_action"],
    }
