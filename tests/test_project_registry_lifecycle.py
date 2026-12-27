"""Regression tests for project lifecycle transitions and read-only dispatch."""

import copy
import json
from pathlib import Path
import unittest

from paper_factory.project_registry import (
    InvalidTransitionError,
    RegistryValidationError,
    select_next_project,
    transition_project,
    validate_registry,
)


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = json.loads((ROOT / "PROJECT_REGISTRY.json").read_text(encoding="utf-8"))


class ProjectRegistryLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.registry = copy.deepcopy(REGISTRY)
        self.active_id = self.registry["projects"][0]["project_id"]
        self.blocked_id = self.registry["projects"][1]["project_id"]

    def test_current_registry_is_valid(self):
        validate_registry(self.registry)

    def test_allowed_transition_returns_copy_and_preserves_identity(self):
        original = copy.deepcopy(self.registry)
        result = transition_project(
            self.registry,
            self.active_id,
            "VALIDATING",
            at_utc="2026-12-27T01:20:00Z",
        )
        self.assertEqual(self.registry, original)
        changed = next(p for p in result["projects"] if p["project_id"] == self.active_id)
        self.assertEqual(changed["status"], "VALIDATING")
        self.assertEqual(changed["project_id"], self.active_id)
        self.assertEqual(changed["created_at_utc"], next(
            p for p in original["projects"] if p["project_id"] == self.active_id
        )["created_at_utc"])
        validate_registry(result)

    def test_blocked_transition_requires_explanation(self):
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                self.registry, self.active_id, "BLOCKED",
                at_utc="2026-12-27T01:20:00Z",
            )

    def test_blocked_transition_persists_blocker_and_independent_work(self):
        result = transition_project(
            self.registry, self.active_id, "BLOCKED",
            at_utc="2026-12-27T01:20:00Z",
            blocker="External data dependency unavailable.",
            independent_work="Continue deterministic local validation.",
        )
        item = next(p for p in result["projects"] if p["project_id"] == self.active_id)
        self.assertEqual(item["blocker"], "External data dependency unavailable.")
        self.assertEqual(item["independent_work"], "Continue deterministic local validation.")
        validate_registry(result)

    def test_archived_transition_requires_reason(self):
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                self.registry, self.active_id, "ARCHIVED",
                at_utc="2026-12-27T01:20:00Z",
            )

    def test_terminal_archived_project_cannot_reopen(self):
        result = transition_project(
            self.registry, self.active_id, "ARCHIVED",
            at_utc="2026-12-27T01:20:00Z",
            archive_reason="Superseded after verified completion.",
        )
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                result, self.active_id, "READY",
                at_utc="2026-12-27T01:21:00Z",
            )

    def test_invalid_transition_is_rejected(self):
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                self.registry, self.blocked_id, "COMPLETED",
                at_utc="2026-12-27T01:20:00Z",
            )

    def test_transition_cannot_move_time_backwards(self):
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                self.registry, self.active_id, "VALIDATING",
                at_utc="2026-12-26T00:00:00Z",
            )

    def test_unknown_project_is_rejected(self):
        with self.assertRaises(KeyError):
            transition_project(
                self.registry, "20261227-999999-999", "ACTIVE",
                at_utc="2026-12-27T01:20:00Z",
            )

    def test_dispatch_prefers_existing_active_work_and_is_read_only(self):
        original = copy.deepcopy(self.registry)
        selected = select_next_project(self.registry)
        self.assertEqual(selected["project_id"], self.active_id)
        self.assertEqual(self.registry, original)
        self.assertEqual(set(selected), {"project_id", "title", "status", "priority", "action"})

    def test_dispatch_skips_blocked_projects(self):
        result = select_next_project(self.registry)
        self.assertNotEqual(result["project_id"], self.blocked_id)

    def test_dispatch_respects_active_project_limit_for_new_work(self):
        for project in self.registry["projects"]:
            if project["status"] == "ACTIVE":
                project["status"] = "VALIDATING"
        result = select_next_project(self.registry, max_active_projects=1)
        self.assertIsNone(result)

    def test_dispatch_does_not_run_projects_with_unfinished_dependencies(self):
        project = copy.deepcopy(self.registry["projects"][0])
        project["dependencies"] = [self.blocked_id]
        self.registry["projects"].append(project)
        self.registry["projects"][0]["project_id"] = "20261227-011421-003"
        self.registry["projects"][0]["dependencies"] = []
        # The duplicate-ID mutation above is intentionally corrected by giving
        # the copied project a distinct valid ID and matching creation timestamp.
        self.registry["projects"][-1]["project_id"] = "20261227-011421-004"
        self.registry["projects"][-1]["created_at_utc"] = "2026-12-27T01:14:21Z"
        self.registry["projects"][-1]["dependencies"] = [self.blocked_id]
        self.registry["projects"][-1]["status"] = "READY"
        self.registry["projects"][-1]["blocker"] = None
        self.registry["projects"][-1]["independent_work"] = None
        self.registry["projects"][-1]["archive_reason"] = None
        self.registry["generated_at_utc"] = "2026-12-27T01:20:00Z"
        validate_registry(self.registry)
        selected = select_next_project(self.registry)
        self.assertNotEqual(selected["project_id"], "20261227-011421-004")

    def test_unresolved_dependency_is_rejected(self):
        broken = copy.deepcopy(self.registry)
        broken["projects"][0]["dependencies"] = ["20261227-999999-999"]
        with self.assertRaises(RegistryValidationError):
            validate_registry(broken)

    def test_dependency_cycle_is_rejected(self):
        broken = copy.deepcopy(self.registry)
        first, second = broken["projects"]
        first["dependencies"] = [second["project_id"]]
        second["dependencies"] = [first["project_id"]]
        with self.assertRaises(RegistryValidationError):
            validate_registry(broken)

    def test_duplicate_project_id_is_rejected(self):
        broken = copy.deepcopy(self.registry)
        broken["projects"].append(copy.deepcopy(broken["projects"][0]))
        with self.assertRaises(RegistryValidationError):
            validate_registry(broken)


if __name__ == "__main__":
    unittest.main()
