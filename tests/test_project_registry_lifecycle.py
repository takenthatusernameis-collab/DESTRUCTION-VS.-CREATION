"""Regression tests for project lifecycle transitions and read-only dispatch."""

import copy
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import unittest

from _project_registry_fixtures import registry_with_active_project

from paper_factory.project_registry import (
    InvalidTransitionError,
    RegistryValidationError,
    select_next_project,
    transition_project,
    validate_registry,
)


ROOT = Path(__file__).resolve().parents[1]
CANONICAL_REGISTRY = json.loads(
    (ROOT / "PROJECT_REGISTRY.json").read_text(encoding="utf-8")
)
REGISTRY = registry_with_active_project(CANONICAL_REGISTRY)


def _utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _format_utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


BASE_TIME = max(
    [_utc(REGISTRY["generated_at_utc"])]
    + [
        _utc(project[field])
        for project in REGISTRY["projects"]
        for field in ("created_at_utc", "updated_at_utc", "last_progress_at_utc")
    ]
)
NEXT_TIME = _format_utc(BASE_TIME + timedelta(minutes=1))
AFTER_TIME = _format_utc(BASE_TIME + timedelta(minutes=2))


class ProjectRegistryLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.registry = copy.deepcopy(REGISTRY)
        self.active_id = self.registry["projects"][0]["project_id"]
        self.blocked_id = self.registry["projects"][1]["project_id"]

    def test_current_registry_is_valid(self):
        validate_registry(CANONICAL_REGISTRY)
        validate_registry(self.registry)

    def test_allowed_transition_returns_copy_and_preserves_identity(self):
        original = copy.deepcopy(self.registry)
        result = transition_project(
            self.registry,
            self.active_id,
            "VALIDATING",
            at_utc=NEXT_TIME,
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
                at_utc=NEXT_TIME,
            )

    def test_blocked_transition_persists_blocker_and_independent_work(self):
        result = transition_project(
            self.registry, self.active_id, "BLOCKED",
            at_utc=NEXT_TIME,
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
                at_utc=NEXT_TIME,
            )

    def test_terminal_archived_project_cannot_reopen(self):
        result = transition_project(
            self.registry, self.active_id, "ARCHIVED",
            at_utc=NEXT_TIME,
            archive_reason="Superseded after verified completion.",
        )
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                result, self.active_id, "READY",
                at_utc=AFTER_TIME,
            )

    def test_invalid_transition_is_rejected(self):
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                self.registry, self.blocked_id, "COMPLETED",
                at_utc=NEXT_TIME,
            )

    def test_transition_cannot_move_time_backwards(self):
        active = next(
            project for project in self.registry["projects"]
            if project["project_id"] == self.active_id
        )
        earlier_time = _format_utc(
            _utc(active["updated_at_utc"]) - timedelta(seconds=1)
        )
        self.assertLess(_utc(earlier_time), _utc(active["updated_at_utc"]))
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                self.registry, self.active_id, "VALIDATING",
                at_utc=earlier_time,
            )

    def test_unknown_project_is_rejected(self):
        with self.assertRaises(KeyError):
            transition_project(
                self.registry, "20261227-999999-999", "ACTIVE",
                at_utc=NEXT_TIME,
            )

    def test_dispatch_prefers_existing_active_work_and_is_read_only(self):
        original = copy.deepcopy(self.registry)
        selected = select_next_project(self.registry)
        self.assertEqual(selected["project_id"], self.active_id)
        self.assertEqual(self.registry, original)
        self.assertEqual(set(selected), {"project_id", "title", "status", "priority", "action"})

    def test_dispatch_keeps_active_work_ahead_of_higher_priority_ready_work(self):
        candidate = transition_project(
            self.registry,
            self.blocked_id,
            "READY",
            at_utc=NEXT_TIME,
        )
        active = next(
            project for project in candidate["projects"]
            if project["project_id"] == self.active_id
        )
        ready = next(
            project for project in candidate["projects"]
            if project["project_id"] == self.blocked_id
        )
        active["priority"] = "P3"
        ready["priority"] = "P0"
        validate_registry(candidate)

        selected = select_next_project(candidate)

        self.assertEqual(selected["project_id"], self.active_id)
        self.assertEqual(selected["status"], "ACTIVE")
        self.assertEqual(selected["priority"], "P3")

    def test_dispatch_prefers_active_within_the_same_priority(self):
        candidate = transition_project(
            self.registry,
            self.blocked_id,
            "READY",
            at_utc=NEXT_TIME,
        )
        active = next(
            project for project in candidate["projects"]
            if project["project_id"] == self.active_id
        )
        ready = next(
            project for project in candidate["projects"]
            if project["project_id"] == self.blocked_id
        )
        active["priority"] = ready["priority"] = "P1"
        validate_registry(candidate)

        selected = select_next_project(candidate)

        self.assertEqual(selected["project_id"], self.active_id)
        self.assertEqual(selected["status"], "ACTIVE")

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
        for project in self.registry["projects"]:
            project["status"] = "BLOCKED"
            project["blocker"] = "Waiting on prerequisite."
            project["independent_work"] = "No dispatch until prerequisite completes."
        project = copy.deepcopy(self.registry["projects"][0])
        project["project_id"] = "20261227-011421-003"
        project["status"] = "READY"
        project["dependencies"] = [self.blocked_id]
        project["blocker"] = None
        project["independent_work"] = None
        project["archive_reason"] = None
        self.registry["projects"].append(project)
        self.registry["generated_at_utc"] = NEXT_TIME
        validate_registry(self.registry)
        self.assertIsNone(select_next_project(self.registry))

    def test_project_type_must_match_schema_enum_and_type(self):
        for invalid in ("unknown-workstream", [], {}):
            with self.subTest(project_type=invalid):
                broken = copy.deepcopy(self.registry)
                broken["projects"][0]["project_type"] = invalid
                with self.assertRaises(RegistryValidationError):
                    validate_registry(broken)

    def test_risk_level_must_match_schema_enum_and_type(self):
        for invalid in ("unbounded", [], {}):
            with self.subTest(risk_level=invalid):
                broken = copy.deepcopy(self.registry)
                broken["projects"][0]["risk_level"] = invalid
                with self.assertRaises(RegistryValidationError):
                    validate_registry(broken)

    def test_branch_must_be_nonempty_string_or_null(self):
        for invalid in ("", "   ", 7, [], {}):
            with self.subTest(branch=invalid):
                broken = copy.deepcopy(self.registry)
                broken["projects"][0]["branch"] = invalid
                with self.assertRaises(RegistryValidationError):
                    validate_registry(broken)

    def test_non_string_dependency_is_rejected_without_type_error(self):
        broken = copy.deepcopy(self.registry)
        broken["projects"][0]["dependencies"] = [[]]
        with self.assertRaises(RegistryValidationError):
            validate_registry(broken)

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
