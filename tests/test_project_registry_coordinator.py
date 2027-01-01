"""Regression tests for serialized, version-bound read-only selection."""

import copy
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from paper_factory.project_registry import select_next_project
from paper_factory.project_registry_coordinator import (
    CoordinatedSelection,
    SelectedProject,
    select_persisted_next_project,
)
from paper_factory.project_registry_store import (
    ProjectRegistryStore,
    RegistryNotInitializedError,
    RegistryStoreError,
)

ROOT = Path(__file__).resolve().parents[1]
SEED = json.loads((ROOT / "PROJECT_REGISTRY.json").read_text(encoding="utf-8"))


class ProjectRegistryCoordinatorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.database = root / "state" / "registry.sqlite3"
        self.snapshot = root / "PROJECT_REGISTRY.json"
        self.store = ProjectRegistryStore(self.database, self.snapshot)
        self.initial = self.store.load(SEED)

    def test_selection_is_bound_to_loaded_version_and_does_not_write(self):
        before = copy.deepcopy(self.initial.registry)
        with sqlite3.connect(self.database) as connection:
            receipt_count_before = connection.execute(
                "SELECT COUNT(*) FROM registry_operations"
            ).fetchone()[0]

        result = select_persisted_next_project(self.store)

        self.assertIsInstance(result, CoordinatedSelection)
        self.assertEqual(result.registry_version, self.initial.version)
        expected = select_next_project(before)
        self.assertEqual(
            result.selected_project,
            None if expected is None else SelectedProject(**expected),
        )
        self.assertEqual(self.store.load().registry, before)
        self.assertEqual(self.store.load().version, result.registry_version)
        with sqlite3.connect(self.database) as connection:
            receipt_count_after = connection.execute(
                "SELECT COUNT(*) FROM registry_operations"
            ).fetchone()[0]
        self.assertEqual(receipt_count_after, receipt_count_before)

    def test_no_eligible_project_still_returns_exact_registry_version(self):
        blocked = copy.deepcopy(SEED)
        for project in blocked["projects"]:
            project["status"] = "BLOCKED"
            project["blocker"] = "Held for this read-only selection test."
            project["independent_work"] = "No lifecycle mutation is authorized."
        store = ProjectRegistryStore(
            Path(self.temp.name) / "blocked.sqlite3",
            Path(self.temp.name) / "blocked.json",
        )
        seeded = store.load(blocked)

        result = select_persisted_next_project(store)

        self.assertEqual(result.registry_version, seeded.version)
        self.assertIsNone(result.selected_project)

    def test_uninitialized_store_fails_closed_without_seeding(self):
        root = Path(self.temp.name) / "uninitialized"
        store = ProjectRegistryStore(root / "registry.sqlite3", root / "snapshot.json")

        with self.assertRaises(RegistryNotInitializedError):
            select_persisted_next_project(store)

        self.assertFalse((root / "snapshot.json").exists())

    def test_invalid_persisted_payload_fails_closed(self):
        with sqlite3.connect(self.database) as connection:
            payload = b"{}"
            connection.execute(
                "UPDATE registry_state SET payload = ?, version = ? WHERE singleton = 1",
                (payload, hashlib.sha256(payload).hexdigest()),
            )

        with self.assertRaises(RegistryStoreError):
            select_persisted_next_project(self.store)

    def test_coordinator_serializes_concurrent_store_reads(self):
        second_root = Path(self.temp.name) / "second"
        second_store = ProjectRegistryStore(
            second_root / "registry.sqlite3",
            second_root / "snapshot.json",
        )
        second_store.load(SEED)
        stores = (self.store, second_store)
        barrier = threading.Barrier(2)
        state_lock = threading.Lock()
        active = 0
        maximum_active = 0
        original_load = ProjectRegistryStore.load
        errors = []

        def tracked_load(store, *args, **kwargs):
            nonlocal active, maximum_active
            with state_lock:
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                time.sleep(0.03)
                return original_load(store, *args, **kwargs)
            finally:
                with state_lock:
                    active -= 1

        def run(store):
            try:
                barrier.wait(timeout=2)
                select_persisted_next_project(store)
            except Exception as exc:  # surfaced in the main test thread
                errors.append(exc)

        with patch.object(ProjectRegistryStore, "load", new=tracked_load):
            threads = [threading.Thread(target=run, args=(store,)) for store in stores]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=3)
                self.assertFalse(thread.is_alive(), "coordinator thread did not finish")

        self.assertEqual(errors, [])
        self.assertEqual(maximum_active, 1)

    def test_non_store_objects_are_rejected(self):
        with self.assertRaises(TypeError):
            select_persisted_next_project(object())


if __name__ == "__main__":
    unittest.main()
