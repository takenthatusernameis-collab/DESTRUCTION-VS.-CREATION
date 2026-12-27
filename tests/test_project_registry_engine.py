"""Tests for pure project lifecycle validation and deterministic dispatch."""
import copy
import unittest

from governance.project_registry import (
    InvalidTransitionError,
    RegistryValidationError,
    require_valid_registry,
    select_next_task,
    validate_registry,
    validate_transition,
)


def project(
    pid, *, status="READY", priority="P2", dependencies=None, parent=None,
    blocker=None, independent_work=None, archive_reason=None,
    created="2026-12-27T00:00:00Z",
):
    return {
        "project_id": pid,
        "title": pid,
        "objective": "test objective",
        "created_at_utc": created,
        "updated_at_utc": "2026-12-27T00:10:00Z",
        "status": status,
        "priority": priority,
        "project_type": "research",
        "parent_project_id": parent,
        "dependencies": list(dependencies or []),
        "next_action": "perform bounded task",
        "acceptance_criteria": ["criterion"],
        "last_progress_at_utc": "2026-12-27T00:05:00Z",
        "last_execution_id": "test-run",
        "owner_role": "research",
        "branch": None,
        "evidence_paths": ["README.md"],
        "risk_level": "low",
        "resource_budget": {},
        "archive_reason": archive_reason,
        "blocker": blocker,
        "independent_work": independent_work,
    }


def registry(*projects):
    return {
        "schema_version": 1,
        "generated_at_utc": "2026-12-27T00:15:00Z",
        "projects": list(projects),
    }


class ProjectRegistryEngineTests(unittest.TestCase):
    def test_valid_registry_has_no_errors(self):
        value = registry(project("20261227-000000-001"))
        self.assertEqual(validate_registry(value), ())
        require_valid_registry(value)

    def test_duplicate_ids_and_unresolved_dependencies_are_rejected(self):
        item = project("20261227-000000-001", dependencies=["20261227-000000-999"])
        value = registry(item, copy.deepcopy(item))
        errors = validate_registry(value)
        self.assertTrue(any("duplicate" in error for error in errors))
        self.assertTrue(any("unresolved dependency" in error for error in errors))
        with self.assertRaises(RegistryValidationError):
            require_valid_registry(value)

    def test_dependency_cycle_is_rejected(self):
        a = project("20261227-000000-001", dependencies=["20261227-000000-002"])
        b = project("20261227-000000-002", dependencies=["20261227-000000-001"])
        self.assertTrue(any("dependencies: cycle" in error for error in validate_registry(registry(a, b))))

    def test_parent_cycle_is_rejected(self):
        a = project("20261227-000000-001", parent="20261227-000000-002")
        b = project("20261227-000000-002", parent="20261227-000000-001")
        self.assertTrue(any("parents: cycle" in error for error in validate_registry(registry(a, b))))

    def test_blocked_and_archived_records_require_explanations(self):
        blocked = project("20261227-000000-001", status="BLOCKED")
        archived = project("20261227-000000-002", status="ARCHIVED")
        errors = validate_registry(registry(blocked, archived))
        self.assertTrue(any("blocker: required" in error for error in errors))
        self.assertTrue(any("independent_work: required" in error for error in errors))
        self.assertTrue(any("archive_reason: required" in error for error in errors))

    def test_transition_graph_allows_forward_and_recovery_paths(self):
        validate_transition({"status": "READY"}, "ACTIVE")
        validate_transition({"status": "BLOCKED"}, "READY")
        validate_transition(
            {"status": "ACTIVE"}, "BLOCKED",
            blocker="dependency", independent_work="offline validation",
        )
        validate_transition({"status": "COMPLETED"}, "ARCHIVED", reason="superseded")
        validate_transition({"status": "VALIDATING"}, "COMPLETED")
        validate_transition({"status": "ACTIVE"}, "ACTIVE")

    def test_transition_graph_rejects_skipping_validation_and_missing_reasons(self):
        with self.assertRaises(InvalidTransitionError):
            validate_transition({"status": "ACTIVE"}, "COMPLETED")
        with self.assertRaises(InvalidTransitionError):
            validate_transition({"status": "ARCHIVED"}, "READY")
        with self.assertRaises(InvalidTransitionError):
            validate_transition({"status": "COMPLETED"}, "ARCHIVED")
        with self.assertRaises(InvalidTransitionError):
            validate_transition({"status": "ACTIVE"}, "BLOCKED")

    def test_dispatch_is_priority_then_creation_order_and_read_only(self):
        p2 = project("20261227-000000-001", priority="P2")
        p0 = project("20261227-000000-002", priority="P0")
        p0_later = project(
            "20261227-000001-003", priority="P0",
            created="2026-12-27T00:01:00Z",
        )
        value = registry(p2, p0_later, p0)
        before = copy.deepcopy(value)
        selected = select_next_task(value, max_active_projects=4, max_tasks=2)
        self.assertEqual(
            [p["project_id"] for p in selected],
            [p0["project_id"], p0_later["project_id"]],
        )
        self.assertEqual(value, before)

    def test_dispatch_requires_completed_dependencies_and_active_parent(self):
        done = project("20261227-000000-001", status="COMPLETED")
        waiting = project(
            "20261227-000000-002",
            dependencies=[done["project_id"]], priority="P1",
        )
        blocked_parent = project(
            "20261227-000000-003", status="BLOCKED",
            blocker="external", independent_work="offline tests",
        )
        child = project(
            "20261227-000000-004", parent=blocked_parent["project_id"],
            priority="P0",
        )
        selected = select_next_task(registry(done, waiting, blocked_parent, child))
        self.assertEqual([p["project_id"] for p in selected], [waiting["project_id"]])

    def test_dispatch_respects_active_capacity_and_task_budget(self):
        active = project("20261227-000000-001", status="ACTIVE")
        ready = project("20261227-000000-002")
        value = registry(active, ready)
        self.assertEqual(select_next_task(value, max_active_projects=1), ())
        self.assertEqual(select_next_task(value, max_active_projects=2, max_tasks=0), ())

    def test_registry_rejects_malformed_ids_and_unhashable_dependencies(self):
        bad_id = project("not-a-valid-project-id")
        bad_deps = project(
            "20261227-000000-002",
            dependencies=[{"unexpected": "object"}],
        )
        errors = validate_registry(registry(bad_id, bad_deps))
        self.assertTrue(any("invalid immutable ID" in error for error in errors))
        self.assertTrue(any("string list" in error for error in errors))\n\n    def test_registry_reports_unhashable_parent_and_risk_values_without_crashing(self):\n        malformed = project("20261227-000000-001", parent={"bad": "parent"})\n        malformed["risk_level"] = {"bad": "risk"}\n        errors = validate_registry(registry(malformed))\n        self.assertTrue(any("parent_project_id" in error for error in errors))\n        self.assertTrue(any("risk_level" in error for error in errors))

    def test_dispatch_rejects_invalid_budgets(self):
        value = registry(project("20261227-000000-001"))
        with self.assertRaises(ValueError):
            select_next_task(value, max_tasks=-1)
        with self.assertRaises(ValueError):
            select_next_task(value, max_active_projects=True)

    def test_selector_does_not_dispatch_blocked_or_active_projects(self):
        blocked = project(
            "20261227-000000-001", status="BLOCKED",
            blocker="waiting", independent_work="other work",
        )
        active = project("20261227-000000-002", status="ACTIVE")
        self.assertEqual(select_next_task(registry(blocked, active)), ())


if __name__ == "__main__":
    unittest.main()
