"""Pure registry validation and read-only task selection.

No function in this module writes files, performs network access, schedules work,
or mutates project records. Persistence belongs to a separately authorized writer.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Mapping

STATUSES = frozenset({"PROPOSED", "READY", "ACTIVE", "BLOCKED", "VALIDATING", "COMPLETED", "ARCHIVED"})
PRIORITIES = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
PROJECT_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]{3}$")
ALLOWED_TRANSITIONS = {
    "PROPOSED": frozenset({"READY", "BLOCKED", "ARCHIVED"}),
    "READY": frozenset({"ACTIVE", "BLOCKED", "ARCHIVED"}),
    "ACTIVE": frozenset({"VALIDATING", "BLOCKED", "ARCHIVED"}),
    "BLOCKED": frozenset({"READY", "ACTIVE", "ARCHIVED"}),
    "VALIDATING": frozenset({"ACTIVE", "BLOCKED", "COMPLETED"}),
    "COMPLETED": frozenset({"ARCHIVED"}),
    "ARCHIVED": frozenset(),
}
REQUIRED_FIELDS = frozenset({
    "project_id", "title", "objective", "created_at_utc", "updated_at_utc",
    "status", "priority", "project_type", "parent_project_id", "dependencies",
    "next_action", "acceptance_criteria", "last_progress_at_utc",
    "last_execution_id", "owner_role", "branch", "evidence_paths",
    "risk_level", "resource_budget", "archive_reason", "blocker", "independent_work",
})


class RegistryValidationError(ValueError):
    """Raised when a registry violates its cross-record contract."""


class InvalidTransitionError(ValueError):
    """Raised when a requested lifecycle transition is not permitted."""


def _utc(value: Any, field: str, errors: list[str]) -> datetime | None:
    if not isinstance(value, str) or not value.endswith("Z"):
        errors.append(f"{field}: expected UTC RFC3339 timestamp ending in Z")
        return None
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        errors.append(f"{field}: invalid timestamp")
        return None
    if parsed.utcoffset() is None or parsed.utcoffset().total_seconds() != 0:
        errors.append(f"{field}: timestamp is not UTC")
        return None
    return parsed


def validate_registry(registry: Mapping[str, Any]) -> tuple[str, ...]:
    """Return all detectable contract violations without mutating input."""
    if not isinstance(registry, Mapping):
        raise RegistryValidationError("registry must be a mapping")
    errors: list[str] = []
    if set(registry) != {"schema_version", "generated_at_utc", "projects"}:
        errors.append("root: unexpected or missing fields")
    if type(registry.get("schema_version")) is not int or registry["schema_version"] != 1:
        errors.append("schema_version: expected integer 1")
    generated = _utc(registry.get("generated_at_utc"), "generated_at_utc", errors)
    projects = registry.get("projects")
    if not isinstance(projects, list):
        errors.append("projects: expected list")
        return tuple(errors)

    by_id: dict[str, Mapping[str, Any]] = {}
    for index, project in enumerate(projects):
        prefix = f"projects[{index}]"
        if not isinstance(project, Mapping):
            errors.append(f"{prefix}: expected object")
            continue
        if set(project) != REQUIRED_FIELDS:
            errors.append(f"{prefix}: unexpected or missing fields")
        project_id = project.get("project_id")
        valid_id = isinstance(project_id, str) and PROJECT_ID_RE.fullmatch(project_id) is not None
        if not valid_id:
            errors.append(f"{prefix}.project_id: invalid immutable ID")
        elif project_id in by_id:
            errors.append(f"{prefix}.project_id: duplicate {project_id}")
        else:
            by_id[project_id] = project

        for field in ("title", "objective", "next_action", "last_execution_id", "owner_role", "project_type"):
            if not isinstance(project.get(field), str) or not project[field].strip():
                errors.append(f"{prefix}.{field}: expected non-empty string")
        status = project.get("status")
        if not isinstance(status, str) or status not in STATUSES:
            errors.append(f"{prefix}.status: unsupported lifecycle state")
        priority = project.get("priority")
        if not isinstance(priority, str) or priority not in PRIORITIES:
            errors.append(f"{prefix}.priority: unsupported priority")
        risk_level = project.get("risk_level")\n        if not isinstance(risk_level, str) or risk_level not in {"low", "medium", "high", "critical"}:
            errors.append(f"{prefix}.risk_level: unsupported risk level")

        created = _utc(project.get("created_at_utc"), f"{prefix}.created_at_utc", errors)
        updated = _utc(project.get("updated_at_utc"), f"{prefix}.updated_at_utc", errors)
        progress = _utc(project.get("last_progress_at_utc"), f"{prefix}.last_progress_at_utc", errors)
        if created and updated and created > updated:
            errors.append(f"{prefix}: created_at_utc is after updated_at_utc")
        if progress and updated and progress > updated:
            errors.append(f"{prefix}: last_progress_at_utc is after updated_at_utc")
        if generated and updated and updated > generated:
            errors.append(f"{prefix}: updated_at_utc is after registry generation")
        if created and valid_id and created.strftime("%Y%m%d-%H%M%S") != project_id[:15]:
            errors.append(f"{prefix}.project_id: timestamp prefix does not match created_at_utc")

        dependencies = project.get("dependencies")
        if not isinstance(dependencies, list) or any(not isinstance(item, str) for item in dependencies):
            errors.append(f"{prefix}.dependencies: expected a string list")
            dependencies = []
        elif len(dependencies) != len(set(dependencies)):
            errors.append(f"{prefix}.dependencies: duplicate dependency")
        if valid_id and project_id in dependencies:
            errors.append(f"{prefix}.dependencies: self-dependency")
        parent = project.get("parent_project_id")
        if parent is not None and not isinstance(parent, str):
            errors.append(f"{prefix}.parent_project_id: expected string or null")
        if valid_id and parent == project_id:
            errors.append(f"{prefix}.parent_project_id: self-parent")

        for field in ("acceptance_criteria", "evidence_paths"):
            values = project.get(field)
            if not isinstance(values, list) or not values or any(not isinstance(v, str) or not v.strip() for v in values):
                errors.append(f"{prefix}.{field}: expected non-empty string list")
        if not isinstance(project.get("resource_budget"), Mapping):
            errors.append(f"{prefix}.resource_budget: expected object")
        if status == "BLOCKED":
            if not isinstance(project.get("blocker"), str) or not project["blocker"].strip():
                errors.append(f"{prefix}.blocker: required for BLOCKED")
            if not isinstance(project.get("independent_work"), str) or not project["independent_work"].strip():
                errors.append(f"{prefix}.independent_work: required for BLOCKED")
        elif project.get("blocker") is not None or project.get("independent_work") is not None:
            errors.append(f"{prefix}: blocker fields must be null unless BLOCKED")
        if status == "ARCHIVED":
            if not isinstance(project.get("archive_reason"), str) or not project["archive_reason"].strip():
                errors.append(f"{prefix}.archive_reason: required for ARCHIVED")
        elif project.get("archive_reason") is not None:
            errors.append(f"{prefix}.archive_reason: must be null unless ARCHIVED")

    known = set(by_id)
    for project_id, project in by_id.items():
        for dependency in project.get("dependencies", []):
            if isinstance(dependency, str) and dependency not in known:
                errors.append(f"{project_id}: unresolved dependency {dependency}")
        parent = project.get("parent_project_id")
        if isinstance(parent, str) and parent not in known:
            errors.append(f"{project_id}: unresolved parent {parent}")

    def check_graph(edges: Any, label: str) -> None:
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node: str) -> None:
            if node in visiting:
                errors.append(f"{label}: cycle detected at {node}")
                return
            if node in visited:
                return
            visiting.add(node)
            for target in edges(by_id[node]):
                if isinstance(target, str) and target in by_id:
                    visit(target)
            visiting.remove(node)
            visited.add(node)

        for node in by_id:
            visit(node)

    check_graph(lambda p: p.get("dependencies", []), "dependencies")
    check_graph(lambda p: [p["parent_project_id"]] if p.get("parent_project_id") else [], "parents")
    return tuple(errors)


def require_valid_registry(registry: Mapping[str, Any]) -> None:
    errors = validate_registry(registry)
    if errors:
        raise RegistryValidationError("; ".join(errors))


def validate_transition(
    project: Mapping[str, Any],
    new_status: str,
    *,
    reason: str | None = None,
    blocker: str | None = None,
    independent_work: str | None = None,
) -> None:
    """Validate a proposed transition and required explanation fields."""
    current = project.get("status")
    if not isinstance(current, str) or current not in STATUSES or not isinstance(new_status, str) or new_status not in STATUSES:
        raise InvalidTransitionError("unknown current or target lifecycle state")
    if current == new_status:
        return
    if new_status not in ALLOWED_TRANSITIONS[current]:
        raise InvalidTransitionError(f"transition {current} -> {new_status} is not allowed")
    if new_status == "ARCHIVED" and (not isinstance(reason, str) or not reason.strip()):
        raise InvalidTransitionError("archiving requires a non-empty reason")
    if new_status == "BLOCKED" and (
        not isinstance(blocker, str) or not blocker.strip()
        or not isinstance(independent_work, str) or not independent_work.strip()
    ):
        raise InvalidTransitionError("blocking requires blocker and independent-work explanations")


def select_next_task(
    registry: Mapping[str, Any],
    *,
    max_active_projects: int | None = None,
    max_tasks: int = 1,
) -> tuple[Mapping[str, Any], ...]:
    """Return eligible READY projects in deterministic order; performs no writes."""
    require_valid_registry(registry)
    if not isinstance(max_tasks, int) or isinstance(max_tasks, bool) or max_tasks < 0:
        raise ValueError("max_tasks must be a non-negative integer")
    if max_active_projects is not None and (
        not isinstance(max_active_projects, int)
        or isinstance(max_active_projects, bool)
        or max_active_projects < 0
    ):
        raise ValueError("max_active_projects must be a non-negative integer")
    projects = registry["projects"]
    active_count = sum(p["status"] in {"ACTIVE", "VALIDATING"} for p in projects)
    if max_active_projects is not None and active_count >= max_active_projects:
        return ()
    by_id = {p["project_id"]: p for p in projects}
    candidates = [
        p for p in projects
        if p["status"] == "READY"
        and all(by_id[d]["status"] == "COMPLETED" for d in p["dependencies"])
        and (
            p["parent_project_id"] is None
            or by_id[p["parent_project_id"]]["status"] in {"ACTIVE", "VALIDATING", "COMPLETED"}
        )
    ]
    candidates.sort(key=lambda p: (PRIORITIES[p["priority"]], p["created_at_utc"], p["project_id"]))
    capacity = max_tasks
    if max_active_projects is not None:
        capacity = min(capacity, max(0, max_active_projects - active_count))
    return tuple(candidates[:capacity])
