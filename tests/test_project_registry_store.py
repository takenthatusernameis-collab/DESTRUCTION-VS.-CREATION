"""Regression tests for conflict-safe project-registry persistence."""

import copy
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from paper_factory.project_registry_store import (
    OperationIdentityConflictError,
    ProjectRegistryStore,
    RegistryConflictError,
    RegistryStoreError,
    registry_version,
)


ROOT = Path(__file__).resolve().parents[1]
SEED = json.loads((ROOT / "PROJECT_REGISTRY.json").read_text(encoding="utf-8"))


class ProjectRegistryStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.database = root / "state" / "registry.sqlite3"
        self.snapshot = root / "PROJECT_REGISTRY.json"
        self.store = ProjectRegistryStore(self.database, self.snapshot)
        self.initial = self.store.load(SEED)
        self.candidate = copy.deepcopy(self.initial.registry)
        self.candidate["generated_at_utc"] = "2026-12-27T01:30:00Z"
        self.candidate["projects"][0]["updated_at_utc"] = "2026-12-27T01:30:00Z"
        self.candidate["projects"][0]["last_progress_at_utc"] = "2026-12-27T01:30:00Z"
        self.candidate["projects"][0]["next_action"] = "Verify durable CAS persistence."

    def test_seed_initializes_once_and_snapshot_is_written(self):
        loaded = self.store.load(SEED)
        self.assertEqual(loaded.version, self.initial.version)
        self.assertEqual(json.loads(self.snapshot.read_text()), SEED)

    def test_stale_expected_version_cannot_overwrite_newer_state(self):
        result = self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="stale-writer"
        )
        stale_candidate = copy.deepcopy(self.candidate)
        stale_candidate["projects"][0]["next_action"] = "Overwrite newer state."
        with self.assertRaises(RegistryConflictError):
            self.store.apply(
                stale_candidate, expected_version=self.initial.version, operation_id="late-writer"
            )
        self.assertEqual(self.store.load().version, result.version)

    def test_same_operation_is_idempotent_after_restart(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-1"
        )
        restarted = ProjectRegistryStore(self.database, self.snapshot)
        replay = restarted.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-1"
        )
        self.assertFalse(first.replayed)
        self.assertTrue(replay.replayed)
        self.assertEqual(first.version, replay.version)
        self.assertEqual(first.registry, replay.registry)

    def test_old_operation_replay_does_not_regress_newer_snapshot(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-old"
        )
        later = copy.deepcopy(self.candidate)
        later["generated_at_utc"] = "2026-12-27T01:31:00Z"
        later["projects"][0]["updated_at_utc"] = "2026-12-27T01:31:00Z"
        later["projects"][0]["last_progress_at_utc"] = "2026-12-27T01:31:00Z"
        later["projects"][0]["next_action"] = "Later committed state."
        second = self.store.apply(
            later, expected_version=first.version, operation_id="operation-new"
        )
        replay = self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-old"
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.version, first.version)
        self.assertEqual(self.store.load().version, second.version)
        self.assertEqual(json.loads(self.snapshot.read_text()), later)

    def test_reused_operation_id_with_different_payload_fails_closed(self):
        self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-2"
        )
        different = copy.deepcopy(self.candidate)
        different["projects"][0]["next_action"] = "Different payload."
        with self.assertRaises(OperationIdentityConflictError):
            self.store.apply(
                different, expected_version=self.initial.version, operation_id="operation-2"
            )

    def test_snapshot_is_recovered_after_commit_before_acknowledgement(self):
        self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-3"
        )
        self.snapshot.unlink()
        restarted = ProjectRegistryStore(self.database, self.snapshot)
        replay = restarted.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-3"
        )
        self.assertTrue(replay.replayed)
        self.assertTrue(self.snapshot.exists())
        self.assertEqual(json.loads(self.snapshot.read_text()), self.candidate)

    def test_invalid_candidate_does_not_partially_write(self):
        invalid = copy.deepcopy(self.candidate)
        invalid["projects"][0]["dependencies"] = ["missing-project"]
        with self.assertRaises(RegistryStoreError):
            self.store.apply(
                invalid, expected_version=self.initial.version, operation_id="operation-4"
            )
        self.assertEqual(self.store.load().version, self.initial.version)

    def test_interrupted_transaction_rolls_back_registry_and_operation_receipt(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "CREATE TRIGGER reject_operation BEFORE INSERT ON registry_operations "
                "BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.apply(
                self.candidate, expected_version=self.initial.version, operation_id="interrupted"
            )
        current = self.store.load()
        self.assertEqual(current.version, self.initial.version)
        self.assertEqual(json.loads(self.snapshot.read_text()), self.initial.registry)

    def test_existing_project_identity_cannot_be_removed_or_recreated(self):
        removed = copy.deepcopy(self.candidate)
        removed["projects"].pop()
        with self.assertRaises(RegistryStoreError):
            self.store.apply(
                removed, expected_version=self.initial.version, operation_id="operation-5"
            )

    def test_concurrent_writers_have_one_winner_and_one_stale_rejection(self):
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def writer(operation_id, action):
            store = ProjectRegistryStore(self.database, self.snapshot)
            barrier.wait()
            try:
                result = store.apply(
                    action, expected_version=self.initial.version, operation_id=operation_id
                )
                outcome = ("success", result.version)
            except RegistryConflictError:
                outcome = ("conflict", None)
            with lock:
                outcomes.append(outcome)

        left = copy.deepcopy(self.candidate)
        right = copy.deepcopy(self.candidate)
        left["projects"][0]["next_action"] = "Concurrent writer A."
        right["projects"][0]["next_action"] = "Concurrent writer B."
        threads = [
            threading.Thread(target=writer, args=("concurrent-A", left)),
            threading.Thread(target=writer, args=("concurrent-B", right)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sorted(item[0] for item in outcomes), ["conflict", "success"])
        self.assertEqual(len({item[1] for item in outcomes if item[0] == "success"}), 1)

    def test_version_is_a_deterministic_sha256_of_validated_registry(self):
        self.assertEqual(registry_version(self.initial.registry), self.initial.version)


if __name__ == "__main__":
    unittest.main()
