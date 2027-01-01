"""Contract tests for the persistent project registry."""

import json
import re
import unittest
from copy import deepcopy

from _project_registry_fixtures import registry_with_active_project

from paper_factory.project_registry import (
    InvalidTransitionError,
    RegistryValidationError,
    select_next_project,
    transition_project,
    validate_registry,
)
from datetime import datetime, timedelta
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REGISTRY_PATH = ROOT / "PROJECT_REGISTRY.json"
SCHEMA_PATH = ROOT / "governance" / "project-registry.schema.json"
PROJECT_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9]{3}$")
STATUSES = {
    "PROPOSED", "READY", "ACTIVE", "BLOCKED",
    "VALIDATING", "COMPLETED", "ARCHIVED",
}
PROJECT_TYPES = {
    "research", "data-acquisition", "strategy-validation",
    "accounting-paper-execution", "infrastructure-reliability",
    "independent-validation", "documentation-integration",
}
REQUIRED_PROJECT_FIELDS = {
    "project_id", "title", "objective", "created_at_utc", "updated_at_utc",
    "status", "priority", "project_type", "parent_project_id", "dependencies",
    "next_action", "acceptance_criteria", "last_progress_at_utc",
    "last_execution_id", "owner_role", "branch", "evidence_paths",
    "risk_level", "resource_budget", "archive_reason", "blocker", "independent_work",
}


def parse_utc(value):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("timestamp must be a UTC RFC 3339 string ending in Z")
    parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    if parsed.utcoffset() != timedelta(0):
        raise ValueError("timestamp must be normalized to UTC")
    return parsed




class HostileString(str):
    def strip(self, *args, **kwargs):
        raise AssertionError("hostile string strip executed")

    def endswith(self, *args, **kwargs):
        raise AssertionError("hostile string endswith executed")

class HostileDict(dict):
    def __iter__(self):
        raise AssertionError("hostile dictionary iteration executed")

    def keys(self):
        raise AssertionError("hostile dictionary keys executed")


class HostileInt(int):
    def __lt__(self, other):
        raise AssertionError("hostile integer comparison executed")


class HostileFloat(float):
    def __lt__(self, other):
        raise AssertionError("hostile float comparison executed")


class HostileList(list):
    def __iter__(self):
        raise AssertionError("hostile list iteration executed")


class ProjectRegistryContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
        cls.schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        cls.projects = cls.registry["projects"]
        cls.by_id = {project["project_id"]: project for project in cls.projects}

    def test_root_and_schema_version_are_explicit(self):
        self.assertEqual(self.registry["schema_version"], 1)
        self.assertEqual(self.schema["$schema"], "https://json-schema.org/draft/2020-12/schema")
        self.assertEqual(set(self.registry), {"schema_version", "generated_at_utc", "projects"})
        parse_utc(self.registry["generated_at_utc"])

    def test_timestamps_reject_non_rfc3339_iso8601_variants(self):
        timestamp = self.registry["generated_at_utc"].split(".")[0]
        invalid_values = (
            timestamp.replace("T", " ", 1),
            timestamp[:-1] + ",123Z",
            timestamp.replace("-", "").replace(":", ""),
            timestamp[:-1] + ".1234567Z",
        )
        schema_pattern = self.schema["$defs"]["utc_timestamp"]["pattern"]
        self.assertIsNotNone(
            re.fullmatch(schema_pattern, self.registry["generated_at_utc"])
        )
        fractional_candidate = deepcopy(self.registry)
        fractional_candidate["generated_at_utc"] = timestamp[:-1] + ".123456Z"
        validate_registry(fractional_candidate)

        for invalid in invalid_values:
            with self.subTest(timestamp=invalid):
                candidate = deepcopy(self.registry)
                candidate["generated_at_utc"] = invalid
                with self.assertRaises(RegistryValidationError):
                    validate_registry(candidate)
                self.assertIsNone(re.fullmatch(schema_pattern, invalid))

                for field in ("created_at_utc", "updated_at_utc", "last_progress_at_utc"):
                    project_candidate = deepcopy(self.registry)
                    original = project_candidate["projects"][0][field].split(".")[0]
                    project_candidate["projects"][0][field] = (
                        original.replace("T", " ", 1)
                    )
                    with self.assertRaises(RegistryValidationError):
                        validate_registry(project_candidate)

    def test_schema_version_rejects_boolean_and_non_integer_values(self):
        for invalid in (True, False, 1.0, "1", 2):
            with self.subTest(schema_version=invalid):
                candidate = deepcopy(self.registry)
                candidate["schema_version"] = invalid
                with self.assertRaises(RegistryValidationError):
                    validate_registry(candidate)

    def test_schema_declares_every_required_project_field_and_enum(self):
        schema_project = self.schema["$defs"]["project"]
        self.assertEqual(set(schema_project["required"]), REQUIRED_PROJECT_FIELDS)
        self.assertEqual(set(schema_project["properties"]), REQUIRED_PROJECT_FIELDS)
        self.assertEqual(set(schema_project["properties"]["status"]["enum"]), STATUSES)
        self.assertEqual(set(schema_project["properties"]["priority"]["enum"]), {"P0", "P1", "P2", "P3"})
        self.assertEqual(set(schema_project["properties"]["risk_level"]["enum"]), {"low", "medium", "high", "critical"})

    def test_project_ids_are_unique_and_well_formed(self):
        ids = [project["project_id"] for project in self.projects]
        self.assertEqual(len(ids), len(set(ids)))
        for project_id in ids:
            self.assertRegex(project_id, PROJECT_ID_RE)

    def test_project_records_match_the_required_contract(self):
        self.assertGreater(len(self.projects), 0)
        for project in self.projects:
            with self.subTest(project_id=project.get("project_id")):
                self.assertEqual(set(project), REQUIRED_PROJECT_FIELDS)
                for field in ("title", "objective", "next_action", "last_execution_id", "owner_role"):
                    self.assertIsInstance(project[field], str)
                    self.assertTrue(project[field].strip())
                self.assertIn(project["status"], STATUSES)
                self.assertIn(project["project_type"], PROJECT_TYPES)
                self.assertIn(project["priority"], {"P0", "P1", "P2", "P3"})
                self.assertIn(project["risk_level"], {"low", "medium", "high", "critical"})
                self.assertIsInstance(project["acceptance_criteria"], list)
                self.assertTrue(project["acceptance_criteria"])
                self.assertTrue(all(isinstance(item, str) and item.strip() for item in project["acceptance_criteria"]))
                self.assertIsInstance(project["dependencies"], list)
                self.assertEqual(len(project["dependencies"]), len(set(project["dependencies"])))
                self.assertIsInstance(project["evidence_paths"], list)
                self.assertTrue(project["evidence_paths"])
                self.assertIsInstance(project["resource_budget"], dict)
                if project["status"] == "BLOCKED":
                    self.assertIsInstance(project["blocker"], str)
                    self.assertTrue(project["blocker"].strip())
                    self.assertIsInstance(project["independent_work"], str)
                    self.assertTrue(project["independent_work"].strip())
                else:
                    self.assertIsNone(project["blocker"])
                    self.assertIsNone(project["independent_work"])

    def test_immutable_id_timestamp_matches_creation_time(self):
        generated = parse_utc(self.registry["generated_at_utc"])
        for project in self.projects:
            created = parse_utc(project["created_at_utc"])
            updated = parse_utc(project["updated_at_utc"])
            progress = parse_utc(project["last_progress_at_utc"])
            expected_prefix = created.strftime("%Y%m%d-%H%M%S")
            self.assertEqual(project["project_id"][:15], expected_prefix)
            self.assertLessEqual(created, updated)
            self.assertLessEqual(progress, updated)
            self.assertLessEqual(updated, generated)
            self.assertLessEqual(progress, generated)

    def test_dependencies_and_parent_references_resolve(self):
        known = set(self.by_id)
        for project in self.projects:
            self.assertTrue(set(project["dependencies"]).issubset(known))
            parent = project["parent_project_id"]
            self.assertTrue(parent is None or parent in known)
            self.assertNotIn(project["project_id"], project["dependencies"])
            self.assertNotEqual(parent, project["project_id"])

    def test_dependency_graph_is_acyclic(self):
        visiting = set()
        visited = set()

        def visit(project_id):
            if project_id in visiting:
                self.fail(f"dependency cycle detected at {project_id}")
            if project_id in visited:
                return
            visiting.add(project_id)
            for dependency in self.by_id[project_id]["dependencies"]:
                visit(dependency)
            visiting.remove(project_id)
            visited.add(project_id)

        for project_id in self.by_id:
            visit(project_id)

    def test_parent_graph_is_acyclic(self):
        visiting = set()
        visited = set()

        def visit(project_id):
            if project_id in visiting:
                self.fail(f"parent cycle detected at {project_id}")
            if project_id in visited:
                return
            visiting.add(project_id)
            parent = self.by_id[project_id]["parent_project_id"]
            if parent is not None:
                visit(parent)
            visiting.remove(project_id)
            visited.add(project_id)

        for project_id in self.by_id:
            visit(project_id)

    def test_deep_acyclic_dependency_and_parent_graphs_do_not_overflow_recursion(self):
        from datetime import timezone

        start = datetime(2026, 1, 1, tzinfo=timezone.utc)
        projects = []
        project_ids = [
            f"{(start + timedelta(seconds=index)).strftime('%Y%m%d-%H%M%S')}-000"
            for index in range(1100)
        ]
        for index, project_id in enumerate(project_ids):
            created = start + timedelta(seconds=index)
            next_id = project_ids[index + 1] if index + 1 < len(project_ids) else None
            projects.append({
                "project_id": project_id,
                "title": f"Project {index}",
                "objective": "Exercise deep but valid lifecycle graphs.",
                "created_at_utc": created.isoformat().replace("+00:00", "Z"),
                "updated_at_utc": created.isoformat().replace("+00:00", "Z"),
                "status": "READY",
                "priority": "P3",
                "project_type": "research",
                "parent_project_id": next_id,
                "dependencies": [] if next_id is None else [next_id],
                "next_action": "Validate graph traversal.",
                "acceptance_criteria": ["Deep graph validates without recursion failure."],
                "last_progress_at_utc": created.isoformat().replace("+00:00", "Z"),
                "last_execution_id": f"execution-{index}",
                "owner_role": "research",
                "branch": None,
                "evidence_paths": [f"tests/evidence-{index}.json"],
                "risk_level": "low",
                "resource_budget": {},
                "archive_reason": None,
                "blocker": None,
                "independent_work": None,
            })

        generated = start + timedelta(seconds=1100)
        registry = {
            "schema_version": 1,
            "generated_at_utc": generated.isoformat().replace("+00:00", "Z"),
            "projects": projects,
        }
        validate_registry(registry)

        cyclic = deepcopy(registry)
        cyclic["projects"][-1]["dependencies"] = [project_ids[0]]
        with self.assertRaisesRegex(RegistryValidationError, "dependency cycle detected"):
            validate_registry(cyclic)

    def test_resource_budget_rejects_invalid_limits_and_values(self):
        invalid_values = (
            -1, -0.5, True, False, float("nan"), float("inf"),
            float("-inf"), "", "   ", None, [], {}, {"nested": 1},
        )
        for invalid in invalid_values:
            with self.subTest(resource_budget_value=repr(invalid)):
                candidate = deepcopy(self.registry)
                candidate["projects"][0]["resource_budget"] = {"limit": invalid}
                with self.assertRaises(RegistryValidationError):
                    validate_registry(candidate)

    def test_resource_budget_rejects_empty_or_non_string_keys(self):
        for invalid_key in ("", "   ", 1, None):
            with self.subTest(resource_budget_key=repr(invalid_key)):
                candidate = deepcopy(self.registry)
                candidate["projects"][0]["resource_budget"] = {invalid_key: 1}
                with self.assertRaises(RegistryValidationError):
                    validate_registry(candidate)

    def test_resource_budget_accepts_nonnegative_limits_and_explicit_unknowns(self):
        candidate = deepcopy(self.registry)
        candidate["projects"][0]["resource_budget"] = {
            "zero_limit": 0,
            "count_limit": 4,
            "fractional_limit": 0.25,
            "compute_usage": "unmeasured",
            "notes": "Unknown usage remains explicit.",
        }
        validate_registry(candidate)


    def test_registry_rejects_hostile_container_subclasses_before_traversal(self):
        cases = []
        cases.append(("root dictionary", HostileDict(self.registry)))

        hostile_projects = deepcopy(self.registry)
        hostile_projects["projects"] = HostileList(hostile_projects["projects"])
        cases.append(("projects list", hostile_projects))

        hostile_project = deepcopy(self.registry)
        hostile_project["projects"][0] = HostileDict(hostile_project["projects"][0])
        cases.append(("project dictionary", hostile_project))

        hostile_dependencies = deepcopy(self.registry)
        hostile_dependencies["projects"][0]["dependencies"] = HostileList(
            hostile_dependencies["projects"][0]["dependencies"]
        )
        cases.append(("dependencies list", hostile_dependencies))

        hostile_budget = deepcopy(self.registry)
        hostile_budget["projects"][0]["resource_budget"] = HostileDict(
            hostile_budget["projects"][0]["resource_budget"]
        )
        cases.append(("resource budget dictionary", hostile_budget))

        for label, candidate in cases:
            with self.subTest(container=label):
                with self.assertRaises(RegistryValidationError):
                    validate_registry(candidate)

    def test_registry_rejects_hostile_string_subclasses_before_string_methods(self):
        mutations = (
            lambda candidate: candidate.__setitem__("generated_at_utc", HostileString(candidate["generated_at_utc"])),
            lambda candidate: candidate["projects"][0].__setitem__("title", HostileString("title")),
            lambda candidate: candidate["projects"][0].__setitem__("status", HostileString("READY")),
            lambda candidate: candidate["projects"][0].__setitem__("project_id", HostileString(candidate["projects"][0]["project_id"])),
            lambda candidate: candidate["projects"][0].__setitem__("dependencies", [HostileString("20261201-000000-000")]),
        )
        for index, mutate in enumerate(mutations):
            with self.subTest(field=index):
                candidate = deepcopy(self.registry)
                mutate(candidate)
                with self.assertRaises(RegistryValidationError):
                    validate_registry(candidate)

    def test_registry_rejects_hostile_resource_budget_keys_and_values(self):
        candidate = deepcopy(self.registry)
        candidate["projects"][0]["resource_budget"] = {HostileString("limit"): 1}
        with self.assertRaises(RegistryValidationError):
            validate_registry(candidate)

        candidate = deepcopy(self.registry)
        candidate["projects"][0]["resource_budget"] = {"limit": HostileString("unmeasured")}
        with self.assertRaises(RegistryValidationError):
            validate_registry(candidate)

        for value in (HostileInt(1), HostileFloat(1.0)):
            candidate = deepcopy(self.registry)
            candidate["projects"][0]["resource_budget"] = {"limit": value}
            with self.assertRaises(RegistryValidationError):
                validate_registry(candidate)

    def active_registry_fixture(self):
        registry = registry_with_active_project(self.registry)
        active = next(
            project for project in registry["projects"] if project["status"] == "ACTIVE"
        )
        return registry, active

    def test_lifecycle_transition_requires_strictly_advancing_update_timestamp(self):
        registry, active = self.active_registry_fixture()
        with self.assertRaisesRegex(
            InvalidTransitionError, "must advance beyond project creation/update"
        ):
            transition_project(
                registry,
                active["project_id"],
                "BLOCKED",
                at_utc=active["updated_at_utc"],
                blocker="A verified blocker.",
                independent_work="Continue independent work.",
            )

    def test_lifecycle_transition_accepts_a_later_timestamp(self):
        registry, active = self.active_registry_fixture()
        previous = datetime.fromisoformat(
            active["updated_at_utc"][:-1] + "+00:00"
        )
        generated = datetime.fromisoformat(
            registry["generated_at_utc"][:-1] + "+00:00"
        )
        later = (max(previous, generated) + timedelta(seconds=1)).isoformat().replace(
            "+00:00", "Z"
        )
        candidate = deepcopy(registry)
        transitioned = transition_project(
            candidate,
            active["project_id"],
            "BLOCKED",
            at_utc=later,
            blocker="A verified blocker.",
            independent_work="Continue independent work.",
        )
        updated = next(
            project for project in transitioned["projects"]
            if project["project_id"] == active["project_id"]
        )
        self.assertEqual(updated["updated_at_utc"], later)
        validate_registry(transitioned)

    def test_public_lifecycle_inputs_reject_hostile_subclasses(self):
        registry, active = self.active_registry_fixture()
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                registry, HostileString(active["project_id"]), "BLOCKED",
                at_utc=registry["generated_at_utc"],
                blocker="A verified blocker.", independent_work="Continue independent work.",
            )
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                registry, active["project_id"], HostileString("BLOCKED"),
                at_utc=registry["generated_at_utc"],
                blocker="A verified blocker.", independent_work="Continue independent work.",
            )
        with self.assertRaises(InvalidTransitionError):
            transition_project(
                registry, active["project_id"], "BLOCKED",
                at_utc=registry["generated_at_utc"],
                blocker=HostileString("A verified blocker."),
                independent_work="Continue independent work.",
            )
        with self.assertRaises(ValueError):
            select_next_project(registry, max_active_projects=HostileInt(1))

    def test_archived_projects_require_a_reason(self):
        for project in self.projects:
            if project["status"] == "ARCHIVED":
                self.assertIsInstance(project["archive_reason"], str)
                self.assertTrue(project["archive_reason"].strip())
            else:
                self.assertIsNone(project["archive_reason"])


    def test_existing_active_work_precedes_higher_priority_ready_admission(self):
        candidate = registry_with_active_project(self.registry)
        active, ready = candidate["projects"][:2]
        active["priority"] = "P3"
        ready["status"] = "READY"
        ready["priority"] = "P0"
        ready["blocker"] = None
        ready["independent_work"] = None
        ready["archive_reason"] = None

        selected = select_next_project(candidate, max_active_projects=4)

        self.assertEqual(selected["project_id"], active["project_id"])
        self.assertEqual(selected["status"], "ACTIVE")

    def test_dispatch_orders_variable_precision_progress_timestamps_chronologically(self):
        candidate = deepcopy(self.registry)
        earlier, later = candidate["projects"]
        for project in candidate["projects"]:
            project["status"] = "ACTIVE"
            project["priority"] = "P1"
            project["dependencies"] = []
            project["blocker"] = None
            project["independent_work"] = None
            project["archive_reason"] = None

        # RFC 3339 permits variable fractional precision. Lexical ordering
        # incorrectly places .12Z before .1Z because '2' sorts before 'Z',
        # even though 120 ms is later than 100 ms.
        earlier["last_progress_at_utc"] = "2027-01-01T21:24:06.1Z"
        earlier["updated_at_utc"] = "2027-01-01T21:24:06.1Z"
        later["last_progress_at_utc"] = "2027-01-01T21:24:06.12Z"
        later["updated_at_utc"] = "2027-01-01T21:24:06.12Z"

        selected = select_next_project(candidate, max_active_projects=4)

        self.assertEqual(selected["project_id"], earlier["project_id"])
        self.assertEqual(selected["status"], "ACTIVE")


if __name__ == "__main__":
    unittest.main()
