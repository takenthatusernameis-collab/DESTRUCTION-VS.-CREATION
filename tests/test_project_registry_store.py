"""Regression tests for conflict-safe project-registry persistence."""

import copy
import errno
import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from contextlib import closing
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import paper_factory.project_registry_store as project_registry_store_module

from paper_factory.project_registry_store import (
    OperationIdentityConflictError,
    ProjectRegistryStore,
    RegistryConflictError,
    RegistryNotInitializedError,
    RegistryStoreError,
    RegistryWriteResult,
    SnapshotRecoveryError,
    canonical_registry_bytes,
    registry_version,
)


ROOT = Path(__file__).resolve().parents[1]
SEED = json.loads((ROOT / "PROJECT_REGISTRY.json").read_text(encoding="utf-8"))


def _utc(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _format_utc(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


PROJECT_TIME = max(
    [_utc(SEED["generated_at_utc"])]
    + [
        _utc(project[field])
        for project in SEED["projects"]
        for field in ("created_at_utc", "updated_at_utc", "last_progress_at_utc")
    ]
)
# Keep one minute of headroom so the store can reject a backwards generation
# timestamp independently of the per-project timestamp monotonicity checks.
SEED["generated_at_utc"] = _format_utc(PROJECT_TIME + timedelta(minutes=1))
BASE_TIME = _utc(SEED["generated_at_utc"])
CANDIDATE_TIME = _format_utc(BASE_TIME + timedelta(minutes=1))
LATER_TIME = _format_utc(BASE_TIME + timedelta(minutes=2))


class ProjectRegistryStoreTests(unittest.TestCase):
    def test_connect_closes_native_handle_when_pragma_setup_fails(self):
        class FailingConnection:
            def __init__(self):
                self.row_factory = None
                self.closed = False
                self.statements = []

            def execute(self, statement):
                self.statements.append(statement)
                if statement == "PRAGMA foreign_keys = ON":
                    raise sqlite3.OperationalError("simulated connection setup failure")
                return self

            def close(self):
                self.closed = True

        connection = FailingConnection()
        with patch(
            "paper_factory.project_registry_store.sqlite3.connect",
            return_value=connection,
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "simulated connection setup failure"
            ):
                self.store._connect()

        self.assertTrue(connection.closed)
        self.assertEqual(
            connection.statements,
            [
                "PRAGMA busy_timeout = %d" % self.store._busy_timeout_milliseconds,
                "PRAGMA foreign_keys = ON",
            ],
        )

    def test_connect_uses_pinned_configuration_after_runtime_class_reassignment(self):
        class FakeConnection:
            def __init__(self):
                self.row_factory = None
                self.closed = False
                self.statements = []

            def execute(self, statement):
                self.statements.append(statement)
                return self

            def close(self):
                self.closed = True

        expected_busy_timeout = self.store._busy_timeout_milliseconds
        hostile_dispatches = []
        connection = FakeConnection()

        class HostileLayout:
            def __getattribute__(self, name):
                hostile_dispatches.append(name)
                raise AssertionError("hostile store attribute dispatch executed")

        def reassign_store_class(*args, **kwargs):
            object.__setattr__(self.store, "__class__", HostileLayout)
            return connection

        try:
            with patch(
                "paper_factory.project_registry_store.sqlite3.connect",
                side_effect=reassign_store_class,
            ):
                opened = self.store._connect()
            self.assertIs(opened, connection)
            self.assertIs(connection.row_factory, sqlite3.Row)
            self.assertEqual(
                connection.statements,
                [
                    "PRAGMA busy_timeout = %d" % expected_busy_timeout,
                    "PRAGMA foreign_keys = ON",
                    "PRAGMA synchronous = FULL",
                ],
            )
            self.assertEqual(hostile_dispatches, [])
        finally:
            object.__setattr__(self.store, "__class__", ProjectRegistryStore)

    def test_constructor_bootstrap_pins_helpers_after_connect_class_reassignment(self):
        store = ProjectRegistryStore.__new__(ProjectRegistryStore)
        hostile_dispatches = []

        class FakeConnection:
            def __init__(self):
                self.row_factory = None
                self.next_row = None
                self.closed = False

            def execute(self, statement, parameters=()):
                if statement == "PRAGMA locking_mode = EXCLUSIVE":
                    self.next_row = ("exclusive",)
                elif statement == "PRAGMA user_version":
                    self.next_row = (0,)
                elif statement.startswith(
                    "SELECT type, name, sql FROM sqlite_master"
                ):
                    raise sqlite3.OperationalError(
                        "stop after trusted schema-validator dispatch"
                    )
                return self

            def fetchone(self):
                return self.next_row

            def rollback(self):
                return None

            def close(self):
                self.closed = True

        connection = FakeConnection()

        class HostileLayout:
            def __getattribute__(self, name):
                hostile_dispatches.append(name)
                raise AssertionError("hostile store attribute dispatch executed")

        def reassign_during_connect(*args, **kwargs):
            object.__setattr__(store, "__class__", HostileLayout)
            return connection

        database = self.database.parent / "bootstrap-class-guard" / "registry.sqlite3"
        snapshot = self.snapshot.parent / "bootstrap-class-guard" / "PROJECT_REGISTRY.json"
        try:
            with patch(
                "paper_factory.project_registry_store.sqlite3.connect",
                side_effect=reassign_during_connect,
            ):
                with self.assertRaisesRegex(
                    sqlite3.OperationalError,
                    "stop after trusted schema-validator dispatch",
                ):
                    ProjectRegistryStore.__init__(store, database, snapshot)
            self.assertEqual(hostile_dispatches, [])
            self.assertTrue(connection.closed)
            self.assertFalse(database.exists())
        finally:
            object.__setattr__(store, "__class__", ProjectRegistryStore)

    def test_pathlike_callback_runtime_class_reassignment_is_rejected_before_dispatch(self):
        store = ProjectRegistryStore.__new__(ProjectRegistryStore)
        hostile_dispatches = []
        database = self.database.parent / "pathlike-class-guard" / "registry.sqlite3"

        class HostileLayout:
            def __getattribute__(self, name):
                hostile_dispatches.append(name)
                raise AssertionError("hostile store attribute dispatch executed")

        class ReassigningPath:
            def __fspath__(inner_self):
                object.__setattr__(store, "__class__", HostileLayout)
                return str(database)

        try:
            with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                store.__init__(
                    ReassigningPath(),
                    self.snapshot.parent / "pathlike-class-guard" / "PROJECT_REGISTRY.json",
                )
            self.assertEqual(hostile_dispatches, [])
        finally:
            object.__setattr__(store, "__class__", ProjectRegistryStore)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.database = root / "state" / "registry.sqlite3"
        self.snapshot = root / "PROJECT_REGISTRY.json"
        self.store = ProjectRegistryStore(self.database, self.snapshot)
        self.initial = self.store.load(SEED)
        self.candidate = copy.deepcopy(self.initial.registry)
        self.candidate["generated_at_utc"] = CANDIDATE_TIME
        self.candidate["projects"][0]["updated_at_utc"] = CANDIDATE_TIME
        self.candidate["projects"][0]["last_progress_at_utc"] = CANDIDATE_TIME
        self.candidate["projects"][0]["next_action"] = "Verify durable CAS persistence."

    def test_store_storage_identity_is_immutable_and_cannot_be_reinitialized(self):
        original = {
            "database_path": self.database,
            "snapshot_path": self.snapshot,
            "timeout_seconds": 30.0,
            "_busy_timeout_milliseconds": 30_000,
        }
        alternate_database = self.database.parent / "redirected" / "registry.sqlite3"
        alternate_snapshot = self.snapshot.parent / "redirected" / "PROJECT_REGISTRY.json"
        replacements = {
            "database_path": alternate_database,
            "snapshot_path": alternate_snapshot,
            "timeout_seconds": 0.001,
            "_busy_timeout_milliseconds": 1,
        }

        for name, replacement in replacements.items():
            with self.subTest(attribute=name):
                with self.assertRaises(AttributeError):
                    setattr(self.store, name, replacement)
                with self.assertRaises(AttributeError):
                    object.__setattr__(self.store, name, replacement)
                with self.assertRaises(AttributeError):
                    delattr(self.store, name)

                # Even direct instance-dictionary injection cannot shadow a
                # read-only data descriptor backed by the identity registry.
                self.store.__dict__[name] = replacement
                self.assertEqual(getattr(self.store, name), original[name])

        with self.assertRaisesRegex(
            RegistryStoreError, "already initialized or initializing"
        ):
            self.store.__init__(
                alternate_database, alternate_snapshot, timeout_seconds=0.001
            )

        self.assertEqual(self.store.database_path, self.database)
        self.assertEqual(self.store.snapshot_path, self.snapshot)
        self.assertEqual(self.store.timeout_seconds, 30.0)
        self.assertEqual(self.store._busy_timeout_milliseconds, 30_000)
        self.assertFalse(alternate_database.exists())
        self.assertFalse(alternate_snapshot.exists())
        self.assertEqual(self.store.load().registry, SEED)

    def test_pathlike_callback_cannot_reenter_store_initialization(self):
        database = self.database.parent / "reentrant" / "registry.sqlite3"
        snapshot = self.snapshot.parent / "reentrant" / "PROJECT_REGISTRY.json"
        alternate_database = self.database.parent / "reentrant-redirect" / "registry.sqlite3"
        alternate_snapshot = self.snapshot.parent / "reentrant-redirect" / "PROJECT_REGISTRY.json"
        store = ProjectRegistryStore.__new__(ProjectRegistryStore)

        class ReentrantPath:
            def __fspath__(inner_self):
                with self.assertRaisesRegex(
                    RegistryStoreError, "already initialized or initializing"
                ):
                    store.__init__(alternate_database, alternate_snapshot)
                return str(database)

        store.__init__(ReentrantPath(), snapshot)
        loaded = store.load(SEED)
        self.assertEqual(loaded.registry, SEED)
        self.assertEqual(store.database_path, database)
        self.assertEqual(store.snapshot_path, snapshot)
        self.assertFalse(alternate_database.exists())
        self.assertFalse(alternate_snapshot.exists())

    def test_store_identity_properties_fail_closed_after_class_reassignment(self):
        alternate_database = self.database.parent / "identity-peer.sqlite3"
        alternate_snapshot = self.snapshot.parent / "identity-peer.json"
        alternate = ProjectRegistryStore(alternate_database, alternate_snapshot)

        class HostileLayout:
            def __hash__(self):
                return hash(alternate)

            def __eq__(self, other):
                return True

        self.store.__class__ = HostileLayout
        try:
            with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                ProjectRegistryStore.database_path.fget(self.store)
            with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                ProjectRegistryStore.snapshot_path.fget(self.store)
        finally:
            self.store.__class__ = ProjectRegistryStore

        self.assertEqual(self.store.database_path, self.database)
        self.assertEqual(self.store.snapshot_path, self.snapshot)
        self.assertEqual(alternate.database_path, alternate_database)
        self.assertEqual(alternate.snapshot_path, alternate_snapshot)
        self.assertEqual(self.store.load().registry, SEED)

    def test_store_identity_lookup_rechecks_exact_class_after_lock_acquisition(self):
        entered = threading.Event()
        release = threading.Event()
        outcomes = []

        class PausingLock:
            def __enter__(self):
                entered.set()
                if not release.wait(timeout=2):
                    raise AssertionError("identity lookup was not released")
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        class HostileLayout:
            pass

        def read_database_path():
            try:
                outcomes.append(self.store.database_path)
            except BaseException as exc:
                outcomes.append(exc)

        pausing_lock = PausingLock()
        with patch.object(
            project_registry_store_module,
            "_PROJECT_REGISTRY_STORE_IDENTITY_LOCK",
            pausing_lock,
        ):
            worker = threading.Thread(target=read_database_path)
            worker.start()
            try:
                # The reader is paused at lock acquisition. Reassigning the
                # instance class here used to bypass the pre-lock type check.
                self.assertTrue(entered.wait(timeout=2))
                self.store.__class__ = HostileLayout
            finally:
                release.set()
                worker.join(timeout=2)
                self.store.__class__ = ProjectRegistryStore

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], TypeError)
        self.assertIn("does not support subclassing", str(outcomes[0]))
        self.assertEqual(self.store.database_path, self.database)
        self.assertEqual(self.store.snapshot_path, self.snapshot)
        self.assertEqual(self.store.load().registry, SEED)

    def test_database_and_snapshot_reject_identical_path_before_initialization(self):
        root = self.database.parent / "aliased-path"
        shared = root / "registry.sqlite3"
        with self.assertRaisesRegex(ValueError, "must refer to different files"):
            ProjectRegistryStore(shared, shared)
        self.assertFalse(root.exists())

    def test_database_and_snapshot_reject_symlink_alias_without_overwriting_database(self):
        root = self.database.parent / "symlink-alias"
        root.mkdir()
        database = root / "registry.sqlite3"
        sentinel = b"existing database bytes must remain untouched"
        database.write_bytes(sentinel)
        snapshot_alias = root / "snapshot.json"
        snapshot_alias.symlink_to(database)
        with self.assertRaisesRegex(ValueError, "must refer to different files"):
            ProjectRegistryStore(database, snapshot_alias)
        self.assertEqual(database.read_bytes(), sentinel)
        self.assertTrue(snapshot_alias.is_symlink())

    def test_database_and_snapshot_reject_hardlink_alias_without_overwriting_database(self):
        root = self.database.parent / "hardlink-alias"
        root.mkdir()
        database = root / "registry.sqlite3"
        sentinel = b"existing database bytes must remain untouched"
        database.write_bytes(sentinel)
        snapshot_alias = root / "snapshot.json"
        try:
            os.link(database, snapshot_alias)
        except (OSError, NotImplementedError) as exc:
            self.skipTest(f"hard links are unavailable on this filesystem: {exc}")
        with self.assertRaisesRegex(ValueError, "must refer to different files"):
            ProjectRegistryStore(database, snapshot_alias)
        self.assertEqual(database.read_bytes(), sentinel)
        self.assertTrue(os.path.samefile(database, snapshot_alias))

    def test_timeout_and_operation_identity_reject_hostile_scalar_subclasses(self):
        class HostileFloat(float):
            def __float__(self):
                raise AssertionError("hostile float conversion must not execute")

        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("hostile string strip must not execute")

            def __iter__(self):
                raise AssertionError("hostile string iteration must not execute")

        root = self.database.parent / "hostile-timeout"
        with self.assertRaisesRegex(ValueError, "timeout_seconds"):
            ProjectRegistryStore(
                root / "state" / "registry.sqlite3",
                root / "PROJECT_REGISTRY.json",
                timeout_seconds=HostileFloat(1.0),
            )
        self.assertFalse(root.exists())

        with self.assertRaisesRegex(ValueError, "operation_id"):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id=HostileString("operation-hostile"),
            )
        with self.assertRaisesRegex(ValueError, "expected_version"):
            self.store.apply(
                self.candidate, expected_version=HostileString(self.initial.version),
                operation_id="operation-hostile-version",
            )
        self.assertEqual(self.store.load().version, self.initial.version)

    def test_timeout_seconds_rejects_invalid_values_before_creating_paths(self):
        invalid_values = (
            ("boolean-true", True),
            ("boolean-false", False),
            ("zero", 0),
            ("negative", -1),
            ("nan", float("nan")),
            ("positive-infinity", float("inf")),
            ("negative-infinity", float("-inf")),
            ("string", "30"),
            ("none", None),
            ("sub-millisecond", 0.0009),
            ("above-sqlite-range", 2_147_484.0),
            ("unrepresentable-integer", 10 ** 1000),
        )
        for label, timeout_seconds in invalid_values:
            with self.subTest(label=label):
                root = self.database.parent / f"invalid-timeout-{label}"
                with self.assertRaisesRegex(ValueError, "timeout_seconds"):
                    ProjectRegistryStore(
                        root / "state" / "registry.sqlite3",
                        root / "PROJECT_REGISTRY.json",
                        timeout_seconds=timeout_seconds,
                    )
                self.assertFalse(root.exists())

    def test_timeout_seconds_normalizes_sqlite_and_connection_timeouts(self):
        root = self.database.parent / "normalized-timeout"
        store = ProjectRegistryStore(
            root / "state" / "registry.sqlite3",
            root / "PROJECT_REGISTRY.json",
            timeout_seconds=0.0014,
        )
        self.assertEqual(store._busy_timeout_milliseconds, 1)
        self.assertEqual(store.timeout_seconds, 0.001)

    def test_unsupported_registry_state_schema_version_fails_closed(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "UPDATE registry_state SET schema_version = ? WHERE singleton = 1",
                (ProjectRegistryStore.SCHEMA_VERSION + 1,),
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(RegistryStoreError):
            self.store.load()

    def test_noncanonical_duplicate_key_state_is_rejected_before_snapshot_refresh(self):
        original_snapshot = self.snapshot.read_bytes()
        canonical = canonical_registry_bytes(self.initial.registry)
        self.assertIn(b',"projects":[', canonical)
        noncanonical = canonical.replace(
            b',"projects":[', b',"projects":[],"projects":[', 1
        )
        self.assertNotEqual(noncanonical, canonical)

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE registry_state SET payload = ?, version = ? WHERE singleton = 1",
                (noncanonical, hashlib.sha256(noncanonical).hexdigest()),
            )
            connection.commit()

        with self.assertRaisesRegex(RegistryStoreError, "not canonical JSON"):
            self.store.load()

        # Reject the ambiguous persisted representation before it can replace
        # the last known-good snapshot, even when its byte hash is self-consistent.
        self.assertEqual(self.snapshot.read_bytes(), original_snapshot)


    def test_unsupported_database_schema_version_is_rejected_before_schema_mutation(self):
        database = self.database.parent / "unsupported-schema.sqlite3"
        snapshot = self.snapshot.parent / "unsupported-schema.json"
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
            connection.execute("PRAGMA user_version = 999")
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            RegistryStoreError, "unsupported store schema version: 999"
        ):
            ProjectRegistryStore(database, snapshot)

        connection = sqlite3.connect(database)
        try:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            self.assertEqual(tables, {"sentinel"})
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 999)
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            connection.close()
        self.assertFalse(snapshot.exists())

    def test_unversioned_incompatible_registry_table_is_rejected_without_mutation(self):
        database = self.database.parent / "unversioned-incompatible.sqlite3"
        snapshot = self.snapshot.parent / "unversioned-incompatible.json"
        connection = sqlite3.connect(database)
        try:
            connection.execute("CREATE TABLE registry_state (wrong_column TEXT NOT NULL)")
            connection.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RegistryStoreError, "schema mismatch"):
            ProjectRegistryStore(database, snapshot)

        connection = sqlite3.connect(database)
        try:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"registry_state", "sentinel"})
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "delete")
        finally:
            connection.close()
        self.assertFalse(snapshot.exists())

    def test_versioned_incomplete_registry_schema_is_rejected_without_mutation(self):
        database = self.database.parent / "versioned-incomplete.sqlite3"
        snapshot = self.snapshot.parent / "versioned-incomplete.json"
        initialized = ProjectRegistryStore(database, snapshot)
        connection = sqlite3.connect(database)
        try:
            connection.execute("DROP TABLE registry_operations")
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(RegistryStoreError, "schema is incomplete"):
            ProjectRegistryStore(database, snapshot)

        connection = sqlite3.connect(database)
        try:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"registry_state"})
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], initialized.SCHEMA_VERSION)
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            connection.close()
        self.assertFalse(snapshot.exists())

    def test_unversioned_valid_partial_initialization_is_recovered_transactionally(self):
        database = self.database.parent / "partial-initialization.sqlite3"
        snapshot = self.snapshot.parent / "partial-initialization.json"
        initialized = ProjectRegistryStore(database, snapshot)
        connection = sqlite3.connect(database)
        try:
            connection.execute("DROP TABLE registry_operations")
            connection.execute("PRAGMA user_version = 0")
            connection.commit()
        finally:
            connection.close()

        recovered = ProjectRegistryStore(database, snapshot)
        loaded = recovered.load(SEED)
        self.assertEqual(loaded.registry, SEED)
        connection = sqlite3.connect(database)
        try:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], initialized.SCHEMA_VERSION)
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"registry_state", "registry_operations"})
        finally:
            connection.close()

    def test_seed_initializes_once_and_snapshot_is_written(self):
        loaded = self.store.load(SEED)
        self.assertEqual(loaded.version, self.initial.version)
        self.assertEqual(json.loads(self.snapshot.read_text()), SEED)
        with closing(sqlite3.connect(self.database)) as connection:
            anchor = connection.execute(
                "SELECT operation_id, result_version, request_schema_version "
                "FROM registry_operations"
            ).fetchone()
        self.assertEqual(
            tuple(anchor),
            (ProjectRegistryStore.GENESIS_OPERATION_ID, self.initial.version, 0),
        )

    def test_trigger_cannot_replace_seed_during_initialization(self):
        fresh_database = self.database.parent / "seed-trigger" / "registry.sqlite3"
        fresh_snapshot = self.snapshot.parent / "seed-trigger" / "PROJECT_REGISTRY.json"
        store = ProjectRegistryStore(fresh_database, fresh_snapshot)
        substituted = copy.deepcopy(SEED)
        substituted["projects"][0]["next_action"] = "A trigger substituted this seed."
        substituted_payload = canonical_registry_bytes(substituted)
        substituted_version = registry_version(substituted)

        with closing(sqlite3.connect(fresh_database)) as connection:
            connection.execute(
                f"""
                CREATE TRIGGER substitute_registry_seed_after_insert
                AFTER INSERT ON registry_state
                BEGIN
                    UPDATE registry_state
                    SET payload = X'{substituted_payload.hex()}',
                        version = '{substituted_version}'
                    WHERE singleton = 1;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "registry state changed during seed initialization"
        ):
            store.load(SEED)

        with closing(sqlite3.connect(fresh_database)) as connection:
            row = connection.execute(
                "SELECT schema_version, payload, version FROM registry_state "
                "WHERE singleton = 1"
            ).fetchone()
            self.assertIsNone(row)
            connection.execute("DROP TRIGGER substitute_registry_seed_after_insert")
            connection.commit()

        recovered = store.load(SEED)
        self.assertEqual(recovered.registry, SEED)
        self.assertEqual(json.loads(fresh_snapshot.read_text(encoding="utf-8")), SEED)

    def test_seed_trigger_cannot_create_orphaned_operation_receipts(self):
        fresh_database = self.database.parent / "seed-receipt-trigger" / "registry.sqlite3"
        fresh_snapshot = self.snapshot.parent / "seed-receipt-trigger" / "PROJECT_REGISTRY.json"
        store = ProjectRegistryStore(fresh_database, fresh_snapshot)
        payload_hex = canonical_registry_bytes(SEED).hex()
        version = registry_version(SEED)

        with closing(sqlite3.connect(fresh_database)) as connection:
            connection.execute(
                f"""
                CREATE TRIGGER create_operation_receipt_after_seed
                AFTER INSERT ON registry_state
                BEGIN
                    INSERT INTO registry_operations (
                        operation_id, request_hash, result_payload,
                        result_version, committed_at_utc
                    ) VALUES (
                        'triggered-during-seed',
                        '{"a" * 64}',
                        X'{payload_hex}',
                        '{version}',
                        '2026-12-31T00:00:00Z'
                    );
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError,
            "operation receipts appeared during registry seed initialization",
        ):
            store.load(SEED)

        # The unexpected receipt and the seed row must roll back together.
        with closing(sqlite3.connect(fresh_database)) as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM registry_state WHERE singleton = 1"
            ).fetchone())
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM registry_operations").fetchone()[0],
                0,
            )
            connection.execute("DROP TRIGGER create_operation_receipt_after_seed")
            connection.commit()

        recovered = store.load(SEED)
        self.assertEqual(recovered.registry, SEED)
        self.assertEqual(json.loads(fresh_snapshot.read_text(encoding="utf-8")), SEED)

    def test_missing_registry_state_with_operation_receipts_cannot_be_reseeded(self):
        self.store.apply(
            self.candidate,
            expected_version=self.initial.version,
            operation_id="receipt-survives-state-loss",
        )
        snapshot_before = self.snapshot.read_bytes()

        # Simulate partial/manual database loss: the durable idempotency ledger
        # survives, but its authoritative registry row is gone.
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DELETE FROM registry_state WHERE singleton = 1"
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError,
            "registry state is missing while operation receipts remain",
        ):
            self.store.load(SEED)

        with closing(sqlite3.connect(self.database)) as connection:
            self.assertIsNone(connection.execute(
                "SELECT 1 FROM registry_state WHERE singleton = 1"
            ).fetchone())
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations"
                ).fetchone()[0],
                2,
            )
        self.assertEqual(self.snapshot.read_bytes(), snapshot_before)

    def test_seed_commit_survives_snapshot_refresh_failure(self):
        fresh_database = self.database.parent / "fresh" / "registry.sqlite3"
        fresh_snapshot = self.snapshot.parent / "fresh" / "PROJECT_REGISTRY.json"
        store = ProjectRegistryStore(fresh_database, fresh_snapshot)
        original_snapshot = store._atomic_snapshot

        def fail_snapshot(_payload):
            raise OSError("simulated snapshot failure after seed commit")

        store._atomic_snapshot = fail_snapshot
        with self.assertRaises(SnapshotRecoveryError):
            store.load(SEED)
        store._atomic_snapshot = original_snapshot

        # The seed is committed before snapshot I/O. A retry without a seed
        # must recover the committed state and repair the missing snapshot.
        recovered = store.load()
        self.assertEqual(recovered.registry, SEED)
        self.assertEqual(json.loads(fresh_snapshot.read_text(encoding="utf-8")), SEED)

    def test_directory_fsync_io_error_is_not_silently_reported_as_success(self):
        original_payload = self.snapshot.read_bytes()
        replacement_payload = b'{"snapshot":"new"}'

        with patch(
            "paper_factory.project_registry_store.os.fsync",
            side_effect=[None, OSError(errno.EIO, "simulated directory I/O failure")],
        ):
            with self.assertRaises(SnapshotRecoveryError):
                self.store._refresh_snapshot(replacement_payload)

        # The atomic rename happened, but directory-entry durability was not
        # established. Report recovery rather than claiming a durable refresh.
        self.assertEqual(self.snapshot.read_bytes(), replacement_payload)
        self.assertNotEqual(self.snapshot.read_bytes(), original_payload)

    def test_directory_open_failures_are_not_misclassified_as_fsync_fallback(self):
        replacement_payload = b'{"snapshot":"directory-open-failure"}'
        original_open = os.open

        for error_number in (errno.EIO, errno.EINVAL):
            with self.subTest(error_number=error_number):
                def fail_directory_open(path, flags, *args, **kwargs):
                    if Path(path) == self.snapshot.parent:
                        raise OSError(error_number, "simulated directory-open failure")
                    return original_open(path, flags, *args, **kwargs)

                with patch(
                    "paper_factory.project_registry_store.os.open",
                    side_effect=fail_directory_open,
                ):
                    with self.assertRaises(SnapshotRecoveryError):
                        self.store._refresh_snapshot(replacement_payload)

    def test_bad_directory_descriptor_is_not_treated_as_unsupported_fsync(self):
        replacement_payload = b'{"snapshot":"bad-directory-descriptor"}'

        with patch(
            "paper_factory.project_registry_store.os.fsync",
            side_effect=[None, OSError(errno.EBADF, "simulated bad directory descriptor")],
        ):
            with self.assertRaises(SnapshotRecoveryError):
                self.store._refresh_snapshot(replacement_payload)

    def test_unsupported_directory_fsync_is_the_only_ignored_error(self):
        replacement_payload = b'{"snapshot":"portable"}'

        with patch(
            "paper_factory.project_registry_store.os.fsync",
            side_effect=[None, OSError(errno.EINVAL, "directory fsync unsupported")],
        ):
            self.store._refresh_snapshot(replacement_payload)

        self.assertEqual(self.snapshot.read_bytes(), replacement_payload)

    def test_snapshot_refresh_preserves_registry_integrity_errors(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE registry_state SET schema_version = 999 WHERE singleton = 1"
            )
        with self.assertRaisesRegex(RegistryStoreError, "unsupported registry state schema version"):
            self.store._refresh_current_snapshot()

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

    def test_corrupt_prior_operation_receipt_blocks_load_and_later_writes(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="prior-operation",
        )
        committed_snapshot = self.snapshot.read_bytes()

        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                "UPDATE registry_operations SET result_version = ? WHERE operation_id = ?",
                ("0" * 64, "prior-operation"),
            )

        with self.assertRaisesRegex(
            RegistryStoreError, "operation receipt payload/hash mismatch"
        ):
            self.store.load()

        later = copy.deepcopy(first.registry)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
        later["projects"][0]["next_action"] = "Do not extend a corrupted receipt ledger."

        with self.assertRaisesRegex(
            RegistryStoreError, "operation receipt payload/hash mismatch"
        ):
            self.store.apply(
                later, expected_version=first.version,
                operation_id="must-not-commit",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            state = connection.execute(
                "SELECT payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            self.assertEqual(bytes(state[0]), canonical_registry_bytes(first.registry))
            self.assertEqual(state[1], first.version)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
                    ("must-not-commit",),
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.snapshot.read_bytes(), committed_snapshot)

    def test_replay_rejects_valid_but_substituted_operation_receipt_payload(self):
        self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="tampered-replay",
        )
        substituted = copy.deepcopy(self.candidate)
        substituted["projects"][0]["next_action"] = "Substituted valid receipt payload."
        substituted_payload = canonical_registry_bytes(substituted)
        substituted_version = registry_version(substituted)

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE registry_operations SET result_payload = ?, result_version = ? "
                "WHERE operation_id = ?",
                (substituted_payload, substituted_version, "tampered-replay"),
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "operation receipt request hash does not match its expected version and result"
        ):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="tampered-replay",
            )

        # The stronger ledger validator rejects the corrupted receipt on
        # every read boundary, not only when the operation ID is replayed.
        with self.assertRaisesRegex(
            RegistryStoreError,
            "request hash does not match its expected version and result",
        ):
            self.store.load()
        self.assertEqual(
            json.loads(self.snapshot.read_text(encoding="utf-8")), self.candidate
        )

    def test_old_operation_replay_does_not_regress_newer_snapshot(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version, operation_id="operation-old"
        )
        later = copy.deepcopy(self.candidate)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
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

    def test_snapshot_failure_after_commit_is_recovered_by_same_operation_id(self):
        original_snapshot = self.store._atomic_snapshot

        def fail_snapshot(_payload):
            raise OSError("simulated snapshot failure after database commit")

        self.store._atomic_snapshot = fail_snapshot
        with self.assertRaises(SnapshotRecoveryError):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="commit-before-acknowledgement",
            )
        self.store._atomic_snapshot = original_snapshot

        restarted = ProjectRegistryStore(self.database, self.snapshot)
        replay = restarted.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="commit-before-acknowledgement",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.registry, self.candidate)
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), self.candidate)

    def test_post_commit_reconnect_failure_is_reported_as_recoverable(self):
        original_connect = self.store._connect
        calls = 0

        def fail_snapshot_connection():
            nonlocal calls
            calls += 1
            if calls == 2:
                raise sqlite3.OperationalError("simulated post-commit reconnect failure")
            return original_connect()

        self.store._connect = fail_snapshot_connection
        with self.assertRaises(SnapshotRecoveryError):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="post-commit-reconnect-failure",
            )
        self.store._connect = original_connect

        replay = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="post-commit-reconnect-failure",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.registry, self.candidate)
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), self.candidate)

    def test_post_commit_writer_lock_failure_is_reported_as_recoverable(self):
        original_connect = self.store._connect
        calls = 0

        class FailingBeginConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, statement, *args):
                if statement == "BEGIN IMMEDIATE":
                    raise sqlite3.OperationalError("simulated snapshot writer-lock failure")
                return self.connection.execute(statement, *args)

            def rollback(self):
                return self.connection.rollback()

            def close(self):
                return self.connection.close()

        def fail_snapshot_lock():
            nonlocal calls
            calls += 1
            connection = original_connect()
            return FailingBeginConnection(connection) if calls == 2 else connection

        self.store._connect = fail_snapshot_lock
        with self.assertRaises(SnapshotRecoveryError):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="post-commit-writer-lock-failure",
            )
        self.store._connect = original_connect

        replay = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="post-commit-writer-lock-failure",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.registry, self.candidate)
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), self.candidate)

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

    def test_trigger_cannot_corrupt_registry_state_during_cas_commit(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                CREATE TRIGGER corrupt_registry_state_after_update
                AFTER UPDATE OF payload ON registry_state
                BEGIN
                    UPDATE registry_state
                    SET version = '0000000000000000000000000000000000000000000000000000000000000000'
                    WHERE singleton = 1;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(RegistryStoreError, "registry state changed during write"):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="trigger-corrupts-state",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER corrupt_registry_state_after_update")
            connection.commit()
        current = self.store.load()
        self.assertEqual(current.version, self.initial.version)
        self.assertEqual(current.registry, self.initial.registry)
        self.assertEqual(
            json.loads(self.snapshot.read_text(encoding="utf-8")),
            self.initial.registry,
        )

    def test_operation_receipt_timestamps_require_canonical_rfc3339_utc(self):
        valid = (
            "2026-12-31T03:29:54Z",
            "2026-12-31T03:29:54.1Z",
            "2026-12-31T03:29:54.123456Z",
        )
        invalid = (
            "2026-12-31 03:29:54Z",
            "2026-12-31T03:29:54,123Z",
            "20261231T032954Z",
            "2026-12-31T03:29:54.1234567Z",
            "2026-12-31T03:29:54+00:00",
            "2026-02-30T03:29:54Z",
        )
        for timestamp in valid:
            with self.subTest(timestamp=timestamp):
                ProjectRegistryStore._validate_operation_commit_timestamp(timestamp)
        for timestamp in invalid:
            with self.subTest(timestamp=timestamp):
                with self.assertRaisesRegex(
                    RegistryStoreError,
                    "operation receipt commit timestamp is malformed",
                ):
                    ProjectRegistryStore._validate_operation_commit_timestamp(timestamp)

    def test_trigger_cannot_corrupt_operation_receipt_timestamp_during_cas_commit(self):
        committed_snapshot = self.snapshot.read_bytes()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                CREATE TRIGGER corrupt_operation_timestamp_after_insert
                AFTER INSERT ON registry_operations
                BEGIN
                    UPDATE registry_operations
                    SET committed_at_utc = 'not-a-utc-timestamp'
                    WHERE operation_id = NEW.operation_id;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "operation receipt commit timestamp is malformed"
        ):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="trigger-corrupts-receipt-timestamp",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER corrupt_operation_timestamp_after_insert")
            connection.commit()
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
                    ("trigger-corrupts-receipt-timestamp",),
                ).fetchone()[0],
                0,
            )
        current = self.store.load()
        self.assertEqual(current.version, self.initial.version)
        self.assertEqual(current.registry, self.initial.registry)
        self.assertEqual(self.snapshot.read_bytes(), committed_snapshot)

    def test_trigger_cannot_corrupt_operation_receipt_during_cas_commit(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                CREATE TRIGGER corrupt_operation_receipt_after_insert
                AFTER INSERT ON registry_operations
                BEGIN
                    UPDATE registry_operations
                    SET result_version = '0000000000000000000000000000000000000000000000000000000000000000'
                    WHERE operation_id = NEW.operation_id;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(RegistryStoreError, "operation receipt changed during write"):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="trigger-corrupts-receipt",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER corrupt_operation_receipt_after_insert")
            connection.commit()
        current = self.store.load()
        self.assertEqual(current.version, self.initial.version)
        self.assertEqual(current.registry, self.initial.registry)
        self.assertEqual(
            json.loads(self.snapshot.read_text(encoding="utf-8")),
            self.initial.registry,
        )
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations "
                    "WHERE operation_id IN (?, ?)",
                    ("trigger-corrupts-state", "trigger-corrupts-receipt"),
                ).fetchone()[0],
                0,
            )

    def test_trigger_cannot_change_registry_state_after_receipt_insert(self):
        diverted = copy.deepcopy(self.candidate)
        diverted["projects"][0]["next_action"] = (
            "A receipt trigger must not substitute this registry state."
        )
        diverted_payload = canonical_registry_bytes(diverted)
        diverted_version = hashlib.sha256(diverted_payload).hexdigest()

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                f"""
                CREATE TRIGGER mutate_registry_after_receipt_insert
                AFTER INSERT ON registry_operations
                BEGIN
                    UPDATE registry_state
                    SET payload = X'{diverted_payload.hex()}',
                        version = '{diverted_version}'
                    WHERE singleton = 1;
                END
                """
            )
            connection.commit()

        original_snapshot = self.snapshot.read_bytes()
        with self.assertRaisesRegex(
            RegistryStoreError,
            "registry state changed during write; refusing commit",
        ):
            self.store.apply(
                self.candidate,
                expected_version=self.initial.version,
                operation_id="receipt-trigger-mutates-state",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            state = connection.execute(
                "SELECT payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            self.assertEqual(bytes(state[0]), canonical_registry_bytes(self.initial.registry))
            self.assertEqual(state[1], self.initial.version)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations "
                    "WHERE operation_id = ?",
                    ("receipt-trigger-mutates-state",),
                ).fetchone()[0],
                0,
            )
        self.assertEqual(self.snapshot.read_bytes(), original_snapshot)
        self.assertEqual(self.store.load().registry, self.initial.registry)

    def test_trigger_cannot_reorder_new_operation_receipt_before_its_predecessor(self):
        original_snapshot = self.snapshot.read_bytes()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                CREATE TRIGGER reorder_new_operation_receipt_after_insert
                AFTER INSERT ON registry_operations
                WHEN NEW.operation_id != '__registry_genesis__'
                BEGIN
                    UPDATE registry_operations SET rowid = -1
                    WHERE operation_id = NEW.operation_id;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError,
            "operation receipt changed during write; refusing commit",
        ):
            self.store.apply(
                self.candidate,
                expected_version=self.initial.version,
                operation_id="trigger-reorders-new-receipt",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DROP TRIGGER reorder_new_operation_receipt_after_insert"
            )
            connection.commit()
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations "
                    "WHERE operation_id = ?",
                    ("trigger-reorders-new-receipt",),
                ).fetchone()[0],
                0,
            )
            state = connection.execute(
                "SELECT payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            self.assertEqual(bytes(state[0]), canonical_registry_bytes(self.initial.registry))
            self.assertEqual(state[1], self.initial.version)

        self.assertEqual(self.snapshot.read_bytes(), original_snapshot)
        self.assertEqual(self.store.load().registry, self.initial.registry)

    def test_trigger_cannot_delete_prior_operation_receipts_during_cas_commit(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="prior-operation",
        )
        later = copy.deepcopy(first.registry)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
        later["projects"][0]["next_action"] = "Preserve prior idempotency receipts."

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                """
                CREATE TRIGGER delete_prior_operation_receipts_after_insert
                AFTER INSERT ON registry_operations
                BEGIN
                    DELETE FROM registry_operations
                    WHERE operation_id != NEW.operation_id;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "prior operation receipts changed during write"
        ):
            self.store.apply(
                later, expected_version=first.version,
                operation_id="trigger-deletes-prior-receipt",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DROP TRIGGER delete_prior_operation_receipts_after_insert"
            )
            connection.commit()
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
                    ("trigger-deletes-prior-receipt",),
                ).fetchone()[0],
                0,
            )

        current = self.store.load()
        self.assertEqual(current.version, first.version)
        self.assertEqual(current.registry, first.registry)
        self.assertEqual(
            json.loads(self.snapshot.read_text(encoding="utf-8")),
            first.registry,
        )

        replay = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="prior-operation",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.version, first.version)
        self.assertEqual(replay.registry, first.registry)

    def test_existing_project_identity_cannot_be_removed_or_recreated(self):
        removed = copy.deepcopy(self.candidate)
        removed["projects"].pop()
        with self.assertRaises(RegistryStoreError):
            self.store.apply(
                removed, expected_version=self.initial.version, operation_id="operation-5"
            )

    def test_concurrent_retries_with_same_operation_id_commit_once_and_replay(self):
        barrier = threading.Barrier(2)
        outcomes = []
        errors = []
        lock = threading.Lock()

        def retry():
            store = ProjectRegistryStore(self.database, self.snapshot)
            try:
                barrier.wait(timeout=5)
                result = store.apply(
                    copy.deepcopy(self.candidate),
                    expected_version=self.initial.version,
                    operation_id="concurrent-idempotent-retry",
                )
                outcome = (result.replayed, result.version, result.registry)
            except Exception as exc:
                outcome = None
                with lock:
                    errors.append(exc)
            if outcome is not None:
                with lock:
                    outcomes.append(outcome)

        threads = [threading.Thread(target=retry) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(sorted(outcome[0] for outcome in outcomes), [False, True])
        self.assertEqual(
            {outcome[1] for outcome in outcomes},
            {registry_version(self.candidate)},
        )
        self.assertEqual(
            [outcome[2] for outcome in outcomes],
            [self.candidate, self.candidate],
        )

        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
                    ("concurrent-idempotent-retry",),
                ).fetchone()[0],
                1,
            )
            ProjectRegistryStore._operation_ledger_digest(connection)

        self.assertEqual(self.store.load().registry, self.candidate)
        self.assertEqual(
            json.loads(self.snapshot.read_text(encoding="utf-8")),
            self.candidate,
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

    def test_registry_generation_timestamp_cannot_move_backwards(self):
        stale = copy.deepcopy(self.initial.registry)
        stale["generated_at_utc"] = _format_utc(PROJECT_TIME)
        with self.assertRaises(RegistryStoreError):
            self.store.apply(
                stale, expected_version=self.initial.version,
                operation_id="stale-registry-generation",
            )
        self.assertEqual(self.store.load().version, self.initial.version)
        self.assertEqual(
            json.loads(self.snapshot.read_text(encoding="utf-8")),
            self.initial.registry,
        )

    def test_project_mutation_requires_updated_timestamp_to_advance(self):
        stale = copy.deepcopy(self.initial.registry)
        stale["generated_at_utc"] = CANDIDATE_TIME
        stale["projects"][0]["next_action"] = (
            "Change the task without recording an update timestamp."
        )
        original_snapshot = self.snapshot.read_bytes()

        with self.assertRaisesRegex(
            RegistryStoreError, "updated_at_utc must advance when project fields change"
        ):
            self.store.apply(
                stale, expected_version=self.initial.version,
                operation_id="unrecorded-project-mutation",
            )

        self.assertEqual(self.store.load().version, self.initial.version)
        self.assertEqual(self.snapshot.read_bytes(), original_snapshot)

    def test_project_mutation_with_advanced_updated_timestamp_is_accepted(self):
        candidate = copy.deepcopy(self.initial.registry)
        candidate["generated_at_utc"] = CANDIDATE_TIME
        candidate["projects"][0]["updated_at_utc"] = CANDIDATE_TIME
        candidate["projects"][0]["next_action"] = (
            "Record the mutation with its corresponding update timestamp."
        )
        result = self.store.apply(
            candidate, expected_version=self.initial.version,
            operation_id="recorded-project-mutation",
        )
        self.assertEqual(
            result.registry["projects"][0]["next_action"],
            candidate["projects"][0]["next_action"],
        )

    def test_project_progress_timestamps_cannot_move_backwards(self):
        stale = copy.deepcopy(self.candidate)
        stale["generated_at_utc"] = CANDIDATE_TIME
        previous = self.initial.registry["projects"][0]
        stale_updated = _format_utc(
            _utc(previous["updated_at_utc"]) - timedelta(seconds=1)
        )
        stale_progress = _format_utc(
            _utc(previous["last_progress_at_utc"]) - timedelta(seconds=1)
        )
        self.assertLess(_utc(stale_updated), _utc(previous["updated_at_utc"]))
        self.assertLess(_utc(stale_progress), _utc(previous["last_progress_at_utc"]))
        stale["projects"][0]["updated_at_utc"] = stale_updated
        stale["projects"][0]["last_progress_at_utc"] = stale_progress
        with self.assertRaises(RegistryStoreError):
            self.store.apply(
                stale, expected_version=self.initial.version, operation_id="stale-timestamp"
            )
        self.assertEqual(self.store.load().version, self.initial.version)

    def test_concurrent_commits_cannot_regress_the_json_snapshot(self):
        writer_a = self.store
        writer_b = ProjectRegistryStore(self.database, self.snapshot)
        first_candidate = copy.deepcopy(self.candidate)
        second_candidate = copy.deepcopy(first_candidate)
        second_candidate["generated_at_utc"] = LATER_TIME
        second_candidate["projects"][0]["updated_at_utc"] = LATER_TIME
        second_candidate["projects"][0]["last_progress_at_utc"] = LATER_TIME
        second_candidate["projects"][0]["next_action"] = "Second serialized registry write."
        first_payload = canonical_registry_bytes(first_candidate)
        entered_snapshot = threading.Event()
        release_snapshot = threading.Event()
        second_started = threading.Event()
        original_snapshot = writer_a._atomic_snapshot

        def delayed_snapshot(payload):
            if payload == first_payload:
                entered_snapshot.set()
                if not release_snapshot.wait(timeout=5):
                    raise TimeoutError("test did not release first snapshot writer")
            original_snapshot(payload)

        writer_a._atomic_snapshot = delayed_snapshot
        errors = []

        def first_write():
            try:
                writer_a.apply(
                    first_candidate, expected_version=self.initial.version,
                    operation_id="snapshot-writer-a",
                )
            except Exception as exc:
                errors.append(exc)

        def second_write():
            second_started.set()
            try:
                writer_b.apply(
                    second_candidate, expected_version=registry_version(first_candidate),
                    operation_id="snapshot-writer-b",
                )
            except Exception as exc:
                errors.append(exc)

        thread_a = threading.Thread(target=first_write)
        thread_a.start()
        self.assertTrue(entered_snapshot.wait(timeout=5))
        thread_b = threading.Thread(target=second_write)
        thread_b.start()
        self.assertTrue(second_started.wait(timeout=5))
        time.sleep(0.05)
        release_snapshot.set()
        thread_a.join(timeout=10)
        thread_b.join(timeout=10)
        self.assertFalse(thread_a.is_alive())
        self.assertFalse(thread_b.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), second_candidate)
        self.assertEqual(writer_b.load().registry, second_candidate)

    def test_write_result_rejects_version_not_bound_to_registry_payload(self):
        invalid_versions = (
            "0" * 64,
            "not-a-digest",
            "",
        )
        for version in invalid_versions:
            with self.subTest(version=version):
                with self.assertRaisesRegex(RegistryStoreError, "version must match"):
                    RegistryWriteResult(self.initial.registry, version, False)

    def test_write_result_rejects_hostile_version_subclasses_and_non_boolean_replay_flag(self):
        class HostileString(str):
            def __iter__(self):
                raise AssertionError("hostile version iteration must not execute")

        with self.assertRaisesRegex(RegistryStoreError, "version must match"):
            RegistryWriteResult(
                self.initial.registry, HostileString(self.initial.version), False
            )
        for replayed in (0, 1, "false", None):
            with self.subTest(replayed=replayed):
                with self.assertRaisesRegex(RegistryStoreError, "replayed flag"):
                    RegistryWriteResult(self.initial.registry, self.initial.version, replayed)

    def test_write_result_registry_is_detached_from_input_and_each_read(self):
        supplied = copy.deepcopy(self.initial.registry)
        result = RegistryWriteResult(supplied, self.initial.version, False)

        supplied["projects"].clear()
        first_view = result.registry
        first_view["projects"][0]["title"] = "mutated caller view"
        first_view["projects"][0]["dependencies"].append("forged-dependency")

        self.assertEqual(result.registry, self.initial.registry)
        self.assertEqual(self.store.load().registry, self.initial.registry)
        self.assertEqual(result.version, registry_version(result.registry))

    def test_write_result_revalidates_all_public_reads_after_internal_mutation(self):
        mutations = (
            (
                "payload",
                lambda result: object.__setattr__(result, "_registry_payload", b"{}"),
            ),
            (
                "version",
                lambda result: object.__setattr__(result, "_version", "0" * 64),
            ),
            (
                "replayed",
                lambda result: object.__setattr__(result, "_replayed", 1),
            ),
        )
        for field, mutate in mutations:
            with self.subTest(field=field):
                result = RegistryWriteResult(self.initial.registry, self.initial.version, False)
                mutate(result)
                for accessor in (
                    lambda: result.registry,
                    lambda: result.version,
                    lambda: result.replayed,
                ):
                    with self.assertRaisesRegex(RegistryStoreError, "registry receipt"):
                        accessor()

    def test_write_result_rejects_runtime_class_reassignment_before_hostile_dispatch(self):
        result = RegistryWriteResult(self.initial.registry, self.initial.version, False)
        hostile_calls = []

        class HostileLayout:
            def __getattribute__(self, name):
                hostile_calls.append(("getattribute", name))
                raise AssertionError("hostile attribute dispatch must not execute")

            def _validated_state(self):
                hostile_calls.append(("validated_state", None))
                raise AssertionError("hostile receipt validator must not execute")

        object.__setattr__(result, "__class__", HostileLayout)
        for descriptor in (
            RegistryWriteResult.registry,
            RegistryWriteResult.version,
            RegistryWriteResult.replayed,
        ):
            with self.subTest(property=descriptor.fget.__name__):
                with self.assertRaisesRegex(
                    RegistryStoreError, "exact RegistryWriteResult"
                ):
                    descriptor.fget(result)

        self.assertEqual(hostile_calls, [])
        object.__setattr__(result, "__class__", RegistryWriteResult)
        self.assertEqual(result.registry, self.initial.registry)
        self.assertEqual(result.version, self.initial.version)
        self.assertFalse(result.replayed)

    def test_version_is_a_deterministic_sha256_of_validated_registry(self):
        self.assertEqual(registry_version(self.initial.registry), self.initial.version)


    def test_seeded_load_returns_latest_state_after_concurrent_writer(self):
        fresh_database = self.database.parent / "seed-race" / "registry.sqlite3"
        fresh_snapshot = self.snapshot.parent / "seed-race" / "PROJECT_REGISTRY.json"
        loader = ProjectRegistryStore(fresh_database, fresh_snapshot)
        writer = ProjectRegistryStore(fresh_database, fresh_snapshot)
        seed = copy.deepcopy(SEED)
        seed_version = registry_version(seed)
        candidate = copy.deepcopy(seed)
        candidate["generated_at_utc"] = CANDIDATE_TIME
        candidate["projects"][0]["updated_at_utc"] = CANDIDATE_TIME
        candidate["projects"][0]["last_progress_at_utc"] = CANDIDATE_TIME
        candidate["projects"][0]["next_action"] = "Concurrent writer committed after initial seed."

        refresh_entered = threading.Event()
        allow_refresh = threading.Event()
        original_refresh = loader._refresh_current_snapshot

        def delayed_refresh():
            refresh_entered.set()
            if not allow_refresh.wait(timeout=10):
                raise TimeoutError("test did not release initial-load snapshot refresh")
            return original_refresh()

        loader._refresh_current_snapshot = delayed_refresh
        loaded = []
        errors = []

        def initialize():
            try:
                loaded.append(loader.load(seed))
            except Exception as exc:
                errors.append(exc)

        thread = threading.Thread(target=initialize)
        thread.start()
        self.assertTrue(refresh_entered.wait(timeout=5))
        applied = writer.apply(
            candidate, expected_version=seed_version,
            operation_id="concurrent-first-load-writer",
        )
        allow_refresh.set()
        thread.join(timeout=10)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].version, applied.version)
        self.assertEqual(loaded[0].registry, candidate)
        self.assertEqual(
            json.loads(fresh_snapshot.read_text(encoding="utf-8")), candidate
        )


    def test_new_projects_must_start_in_proposed_state(self):
        for status in ("READY", "ACTIVE", "BLOCKED", "VALIDATING", "COMPLETED", "ARCHIVED"):
            with self.subTest(status=status):
                candidate = copy.deepcopy(self.initial.registry)
                candidate["generated_at_utc"] = CANDIDATE_TIME
                project = copy.deepcopy(candidate["projects"][0])
                project_id = _utc(CANDIDATE_TIME).strftime("%Y%m%d-%H%M%S") + "-003"
                project.update({
                    "project_id": project_id,
                    "title": "New proposed workstream",
                    "objective": "Validate lifecycle admission before scheduling work.",
                    "created_at_utc": CANDIDATE_TIME,
                    "updated_at_utc": CANDIDATE_TIME,
                    "status": status,
                    "priority": "P2",
                    "parent_project_id": None,
                    "dependencies": [],
                    "next_action": "Review the proposal and its acceptance criteria.",
                    "last_progress_at_utc": CANDIDATE_TIME,
                    "last_execution_id": "proposal-creation",
                    "owner_role": "research-maintainer",
                    "branch": None,
                    "archive_reason": "Invalid direct terminal admission." if status == "ARCHIVED" else None,
                    "blocker": "Admission must not bypass proposal review." if status == "BLOCKED" else None,
                    "independent_work": "Review the proposal lifecycle." if status == "BLOCKED" else None,
                })
                candidate["projects"].append(project)
                with self.assertRaisesRegex(RegistryStoreError, "must start in PROPOSED"):
                    self.store.apply(
                        candidate, expected_version=self.initial.version,
                        operation_id="new-project-" + status.lower(),
                    )
                self.assertEqual(self.store.load().version, self.initial.version)

    def test_new_project_can_be_admitted_as_proposed(self):
        candidate = copy.deepcopy(self.initial.registry)
        candidate["generated_at_utc"] = CANDIDATE_TIME
        project = copy.deepcopy(candidate["projects"][0])
        project_id = _utc(CANDIDATE_TIME).strftime("%Y%m%d-%H%M%S") + "-003"
        project.update({
            "project_id": project_id,
            "title": "New proposed workstream",
            "objective": "Validate lifecycle admission before scheduling work.",
            "created_at_utc": CANDIDATE_TIME,
            "updated_at_utc": CANDIDATE_TIME,
            "status": "PROPOSED",
            "priority": "P2",
            "parent_project_id": None,
            "dependencies": [],
            "next_action": "Review the proposal and its acceptance criteria.",
            "last_progress_at_utc": CANDIDATE_TIME,
            "last_execution_id": "proposal-creation",
            "owner_role": "research-maintainer",
            "branch": None,
            "archive_reason": None,
            "blocker": None,
            "independent_work": None,
        })
        candidate["projects"].append(project)
        result = self.store.apply(
            candidate, expected_version=self.initial.version,
            operation_id="new-project-proposed",
        )
        self.assertEqual(result.registry["projects"][-1]["status"], "PROPOSED")


    def test_trigger_cannot_replace_registry_payload_with_matching_digest(self):
        # A digest-only check would accept this coordinated payload+hash rewrite.
        replacement_hash = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                f"""
                CREATE TRIGGER replace_registry_state_after_update
                AFTER UPDATE OF payload ON registry_state
                BEGIN
                    UPDATE registry_state
                    SET payload = X'7B7D', version = '{replacement_hash}'
                    WHERE singleton = 1;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(RegistryStoreError, "registry state changed during write"):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="trigger-replaces-state-payload",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER replace_registry_state_after_update")
            connection.commit()
        current = self.store.load()
        self.assertEqual(current.version, self.initial.version)
        self.assertEqual(current.registry, self.initial.registry)
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), self.initial.registry)
        self.assertNotEqual(b"{}", canonical_registry_bytes(current.registry))

    def test_trigger_cannot_replace_receipt_payload_with_matching_digest(self):
        # The receipt must bind to the exact candidate, not merely any self-consistent JSON.
        replacement_hash = "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                f"""
                CREATE TRIGGER replace_operation_receipt_after_insert
                AFTER INSERT ON registry_operations
                BEGIN
                    UPDATE registry_operations
                    SET result_payload = X'7B7D', result_version = '{replacement_hash}'
                    WHERE operation_id = NEW.operation_id;
                END
                """
            )
            connection.commit()

        with self.assertRaisesRegex(RegistryStoreError, "operation receipt changed during write"):
            self.store.apply(
                self.candidate, expected_version=self.initial.version,
                operation_id="trigger-replaces-receipt-payload",
            )

        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER replace_operation_receipt_after_insert")
            connection.commit()
        current = self.store.load()
        self.assertEqual(current.version, self.initial.version)
        self.assertEqual(current.registry, self.initial.registry)
        self.assertEqual(json.loads(self.snapshot.read_text(encoding="utf-8")), self.initial.registry)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
                    ("trigger-replaces-receipt-payload",),
                ).fetchone()[0],
                0,
            )


    def test_request_hash_corruption_is_detected_before_load_or_later_writes(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="request-hash-integrity",
        )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE registry_operations SET request_hash = ? WHERE operation_id = ?",
                ("0" * 64, "request-hash-integrity"),
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError,
            "request hash does not match its expected version and result",
        ):
            self.store.load()

        later = copy.deepcopy(first.registry)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
        later["projects"][0]["next_action"] = "Do not extend a receipt ledger with a corrupted request binding."
        with self.assertRaisesRegex(
            RegistryStoreError,
            "request hash does not match its expected version and result",
        ):
            self.store.apply(
                later, expected_version=first.version,
                operation_id="blocked-by-request-hash-corruption",
            )

    def test_v1_receipts_migrate_as_explicit_legacy_and_new_receipts_bind_expected_version(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="legacy-before-v2",
        )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DELETE FROM registry_operations WHERE operation_id = ?",
                (ProjectRegistryStore.GENESIS_OPERATION_ID,),
            )
            connection.execute("ALTER TABLE registry_operations DROP COLUMN request_schema_version")
            connection.execute("ALTER TABLE registry_operations DROP COLUMN expected_version")
            connection.execute(
                "UPDATE registry_state SET schema_version = 1 WHERE singleton = 1"
            )
            connection.execute("PRAGMA user_version = 1")
            connection.commit()

        migrated = ProjectRegistryStore(self.database, self.snapshot)
        loaded = migrated.load()
        self.assertEqual(loaded.registry, first.registry)
        self.assertEqual(loaded.version, first.version)
        replay = migrated.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="legacy-before-v2",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.registry, first.registry)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                ProjectRegistryStore.SCHEMA_VERSION,
            )
            receipt = connection.execute(
                "SELECT expected_version, request_schema_version FROM registry_operations "
                "WHERE operation_id = ?",
                ("legacy-before-v2",),
            ).fetchone()
            self.assertEqual(tuple(receipt), (None, 1))

        later = copy.deepcopy(first.registry)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
        later["projects"][0]["next_action"] = "Bind new idempotency receipts to their expected version."
        second = migrated.apply(
            later, expected_version=first.version,
            operation_id="new-v2-bound-receipt",
        )
        self.assertEqual(second.registry, later)
        with closing(sqlite3.connect(self.database)) as connection:
            receipt = connection.execute(
                "SELECT expected_version, request_schema_version FROM registry_operations "
                "WHERE operation_id = ?",
                ("new-v2-bound-receipt",),
            ).fetchone()
            self.assertEqual(tuple(receipt), (first.version, 2))



    def test_v2_store_migration_anchors_the_verified_current_head(self):
        first = self.store.apply(
            self.candidate,
            expected_version=self.initial.version,
            operation_id="v2-before-genesis-migration",
        )
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DELETE FROM registry_operations WHERE operation_id = ?",
                (ProjectRegistryStore.GENESIS_OPERATION_ID,),
            )
            connection.execute(
                "UPDATE registry_state SET schema_version = 2 WHERE singleton = 1"
            )
            connection.execute("PRAGMA user_version = 2")
            connection.commit()

        migrated = ProjectRegistryStore(self.database, self.snapshot)
        self.assertEqual(migrated.load().version, first.version)
        with closing(sqlite3.connect(self.database)) as connection:
            anchor = connection.execute(
                "SELECT expected_version, result_version, request_schema_version "
                "FROM registry_operations WHERE operation_id = ?",
                (ProjectRegistryStore.GENESIS_OPERATION_ID,),
            ).fetchone()
            self.assertEqual(
                tuple(anchor), (first.version, first.version, 0)
            )
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                ProjectRegistryStore.SCHEMA_VERSION,
            )

        later = copy.deepcopy(first.registry)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
        later["projects"][0]["next_action"] = "Continue from the migrated registry anchor."
        self.assertEqual(
            migrated.apply(
                later,
                expected_version=first.version,
                operation_id="v2-migrated-followup",
            ).registry,
            later,
        )

    def test_valid_self_hashed_seed_substitution_is_rejected_before_first_cas(self):
        substituted = copy.deepcopy(self.initial.registry)
        substituted["projects"][0]["next_action"] = "Substitute the seed before any user CAS."
        payload = canonical_registry_bytes(substituted)
        version = registry_version(substituted)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE registry_state SET payload = ?, version = ? WHERE singleton = 1",
                (payload, version),
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "registry state does not match the latest operation receipt"
        ):
            self.store.load()
        with self.assertRaisesRegex(
            RegistryStoreError, "registry state does not match the latest operation receipt"
        ):
            self.store.apply(
                self.candidate,
                expected_version=version,
                operation_id="must-not-extend-substituted-genesis",
            )
        self.assertEqual(
            self.snapshot.read_bytes(), canonical_registry_bytes(self.initial.registry)
        )

    def test_missing_genesis_anchor_fails_closed_even_before_first_user_operation(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DELETE FROM registry_operations WHERE operation_id = ?",
                (ProjectRegistryStore.GENESIS_OPERATION_ID,),
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "registry initialization anchor is missing or duplicated"
        ):
            self.store.load()
        with self.assertRaisesRegex(
            RegistryStoreError, "registry initialization anchor is missing or duplicated"
        ):
            self.store.apply(
                self.candidate,
                expected_version=self.initial.version,
                operation_id="must-not-replace-missing-genesis",
            )

    def test_genesis_operation_identity_is_reserved(self):
        with self.assertRaisesRegex(ValueError, "reserved for the registry initialization anchor"):
            self.store.apply(
                self.candidate,
                expected_version=self.initial.version,
                operation_id=ProjectRegistryStore.GENESIS_OPERATION_ID,
            )
        self.assertEqual(self.store.load().version, self.initial.version)

    def test_load_and_apply_reject_valid_registry_state_detached_from_latest_receipt(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="state-receipt-binding",
        )
        seed_payload = canonical_registry_bytes(SEED)
        seed_version = registry_version(SEED)
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE registry_state SET payload = ?, version = ? WHERE singleton = 1",
                (seed_payload, seed_version),
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError,
            "registry state does not match the latest operation receipt",
        ):
            self.store.load()

        # A valid, self-hashed but detached state must not become the base for
        # a later CAS write or extend an idempotency history.
        with self.assertRaisesRegex(
            RegistryStoreError,
            "registry state does not match the latest operation receipt",
        ):
            self.store.apply(
                self.candidate, expected_version=seed_version,
                operation_id="must-not-extend-detached-state",
            )
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
                    ("must-not-extend-detached-state",),
                ).fetchone()[0],
                0,
            )
        self.assertEqual(
            self.snapshot.read_bytes(), canonical_registry_bytes(first.registry)
        )

    def test_v2_receipt_cas_chain_rejects_recomputed_but_disconnected_expected_version(self):
        first = self.store.apply(
            self.candidate, expected_version=self.initial.version,
            operation_id="cas-chain-first",
        )
        later = copy.deepcopy(first.registry)
        later["generated_at_utc"] = LATER_TIME
        later["projects"][0]["updated_at_utc"] = LATER_TIME
        later["projects"][0]["last_progress_at_utc"] = LATER_TIME
        later["projects"][0]["next_action"] = "Verify the prior CAS version is linked."
        second = self.store.apply(
            later, expected_version=first.version,
            operation_id="cas-chain-second",
        )
        substituted_expected = "0" * 64
        substituted_request_hash = hashlib.sha256(
            substituted_expected.encode("ascii") + b"\0" + canonical_registry_bytes(second.registry)
        ).hexdigest()
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE registry_operations SET expected_version = ?, request_hash = ? "
                "WHERE operation_id = ?",
                (substituted_expected, substituted_request_hash, "cas-chain-second"),
            )
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError,
            "operation receipt expected version does not continue the prior receipt result",
        ):
            self.store.load()

    def test_v1_incomplete_schema_is_rejected_before_migration(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TABLE registry_operations")
            connection.execute(
                "UPDATE registry_state SET schema_version = 1 WHERE singleton = 1"
            )
            connection.execute("PRAGMA user_version = 1")
            connection.commit()

        with self.assertRaisesRegex(
            RegistryStoreError, "versioned registry schema is incomplete"
        ):
            ProjectRegistryStore(self.database, self.snapshot)

        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"registry_state"})



    def test_snapshot_refresh_rejects_valid_registry_detached_from_latest_receipt(self):
        original_snapshot = self.snapshot.read_bytes()
        diverted = copy.deepcopy(self.candidate)
        diverted["projects"][0]["next_action"] = (
            "A self-consistent but receipt-detached state must not reach the snapshot."
        )
        diverted_payload = canonical_registry_bytes(diverted)
        diverted_version = hashlib.sha256(diverted_payload).hexdigest()
        original_refresh = self.store._refresh_current_snapshot

        def detach_state_before_refresh():
            # Simulate an independent writer changing the SQLite projection
            # after the CAS transaction commits but before snapshot recovery.
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute(
                    "UPDATE registry_state SET payload = ?, version = ? WHERE singleton = 1",
                    (diverted_payload, diverted_version),
                )
            return original_refresh()

        self.store._refresh_current_snapshot = detach_state_before_refresh
        try:
            with self.assertRaisesRegex(
                RegistryStoreError,
                "registry state does not match the latest operation receipt",
            ):
                self.store.apply(
                    self.candidate,
                    expected_version=self.initial.version,
                    operation_id="detached-head-before-snapshot-refresh",
                )
        finally:
            self.store._refresh_current_snapshot = original_refresh

        # The last known-good snapshot is preserved, and ordinary loads also
        # fail closed instead of silently adopting the detached projection.
        self.assertEqual(self.snapshot.read_bytes(), original_snapshot)
        with self.assertRaisesRegex(
            RegistryStoreError,
            "registry state does not match the latest operation receipt",
        ):
            self.store.load()



    def test_case_variant_incompatible_registry_objects_are_rejected_before_wal(self):
        cases = (
            (
                "table",
                "REGISTRY_STATE",
                "CREATE TABLE REGISTRY_STATE (wrong_column TEXT NOT NULL)",
                "schema mismatch",
            ),
            (
                "table",
                "REGISTRY_OPERATIONS",
                "CREATE TABLE REGISTRY_OPERATIONS (wrong_column TEXT NOT NULL)",
                "schema mismatch",
            ),
            (
                "view",
                "REGISTRY_STATE",
                "CREATE VIEW REGISTRY_STATE AS SELECT 1 AS wrong_column",
                "is not the expected table",
            ),
        )
        for label, object_name, statement, error in cases:
            with self.subTest(object_type=label, object_name=object_name):
                database = self.database.parent / f"case-variant-{label}-{object_name.lower()}.sqlite3"
                snapshot = self.snapshot.parent / f"case-variant-{label}-{object_name.lower()}.json"
                with closing(sqlite3.connect(database)) as connection:
                    connection.execute(statement)
                    connection.commit()
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )

                with self.assertRaisesRegex(RegistryStoreError, error):
                    ProjectRegistryStore(database, snapshot)

                # Reject the case-variant object before WAL conversion or mutation.
                with closing(sqlite3.connect(database)) as connection:
                    objects = connection.execute(
                        "SELECT type, name FROM sqlite_master "
                        "WHERE name COLLATE NOCASE = ?",
                        (object_name,),
                    ).fetchall()
                    self.assertEqual(
                        [tuple(row) for row in objects],
                        [(label, object_name)],
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA user_version").fetchone()[0],
                        0,
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                self.assertFalse(snapshot.exists())



    def test_registry_serializes_competing_schema_writer_before_preflight(self):
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("PRAGMA journal_mode = DELETE")

        original = ProjectRegistryStore._validate_registry_trigger_inventory
        attempted = False

        def verify_exclusion(connection):
            nonlocal attempted
            original(connection)
            if not attempted:
                attempted = True
                with closing(sqlite3.connect(self.database, timeout=0.01)) as adversary:
                    with self.assertRaises(sqlite3.OperationalError):
                        adversary.execute(
                            "CREATE TRIGGER raced_registry_trigger "
                            "AFTER UPDATE ON registry_state BEGIN SELECT 1; END"
                        )

        with patch.object(
            ProjectRegistryStore,
            "_validate_registry_trigger_inventory",
            side_effect=verify_exclusion,
        ):
            ProjectRegistryStore(self.database, self.snapshot)

        self.assertTrue(attempted)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                    "AND name='raced_registry_trigger'"
                ).fetchone()
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "wal",
            )

    def test_unexpected_registry_triggers_are_rejected_before_wal_mutation(self):
        cases = (
            (
                "registry_state",
                "unexpected_registry_state_update",
                "CREATE TRIGGER unexpected_registry_state_update "
                "AFTER UPDATE ON registry_state BEGIN SELECT 1; END",
            ),
            (
                "registry_operations",
                "unexpected_registry_operations_insert",
                "CREATE TRIGGER unexpected_registry_operations_insert "
                "AFTER INSERT ON registry_operations BEGIN SELECT 1; END",
            ),
        )
        for table_name, trigger_name, statement in cases:
            with self.subTest(table=table_name):
                database = self.database.parent / f"unexpected-trigger-{table_name}.sqlite3"
                snapshot = self.snapshot.parent / f"unexpected-trigger-{table_name}.json"
                ProjectRegistryStore(database, snapshot)
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0].lower(),
                        "delete",
                    )
                    connection.execute(statement)
                    connection.commit()
                    original_version = connection.execute(
                        "PRAGMA user_version"
                    ).fetchone()[0]

                with self.assertRaisesRegex(
                    RegistryStoreError,
                    "unexpected triggers on registry-owned tables",
                ):
                    ProjectRegistryStore(database, snapshot)

                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA user_version").fetchone()[0],
                        original_version,
                    )
                    triggers = connection.execute(
                        "SELECT name, tbl_name FROM sqlite_master "
                        "WHERE type='trigger' AND tbl_name COLLATE NOCASE = ?",
                        (table_name,),
                    ).fetchall()
                    self.assertEqual(
                        [tuple(row) for row in triggers],
                        [(trigger_name, table_name)],
                    )
                self.assertFalse(Path(str(database) + "-wal").exists())
                self.assertFalse(Path(str(database) + "-shm").exists())


    def test_registry_retains_exclusive_writer_reservation_through_wal_switch(self):
        original = ProjectRegistryStore._enable_wal
        writer_blocked = False

        def verify_writer_exclusion(connection):
            nonlocal writer_blocked
            # This hook runs after the preflight transaction committed but
            # immediately before WAL conversion: EXCLUSIVE mode must still
            # exclude a competing schema writer across that boundary.
            with closing(sqlite3.connect(self.database, timeout=0.01)) as adversary:
                with self.assertRaises(sqlite3.OperationalError):
                    adversary.execute(
                        "CREATE TRIGGER raced_after_locked_preflight "
                        "AFTER UPDATE ON registry_state BEGIN SELECT 1; END"
                    )
            writer_blocked = True
            return original(connection)

        with patch.object(
            ProjectRegistryStore,
            "_enable_wal",
            side_effect=verify_writer_exclusion,
        ):
            ProjectRegistryStore(self.database, self.snapshot)

        self.assertTrue(writer_blocked)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "wal",
            )
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                    "AND name='raced_after_locked_preflight'"
                ).fetchone()
            )

    def test_registry_preserves_delete_mode_when_reader_blocks_exclusive_lock(self):
        with closing(sqlite3.connect(self.database)) as setup, setup:
            setup.execute("PRAGMA journal_mode = DELETE")

        reader = sqlite3.connect(self.database, isolation_level=None)
        try:
            reader.execute("BEGIN")
            reader.execute(
                "SELECT singleton FROM registry_state LIMIT 1"
            ).fetchone()
            with self.assertRaises(sqlite3.OperationalError):
                ProjectRegistryStore(
                    self.database, self.snapshot, timeout_seconds=0.001
                )
            with closing(sqlite3.connect(self.database)) as verification:
                self.assertEqual(
                    verification.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )
        finally:
            reader.rollback()
            reader.close()

        # Once the reader releases its lock, initialization can proceed normally.
        ProjectRegistryStore(self.database, self.snapshot)
        with closing(sqlite3.connect(self.database)) as verification:
            self.assertEqual(
                verification.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "wal",
            )


    def test_registry_serializes_competing_writer_during_existing_wal_preflight(self):
        original = ProjectRegistryStore._validate_registry_trigger_inventory
        attempted = False

        def verify_exclusion(connection):
            nonlocal attempted
            original(connection)
            if not attempted:
                attempted = True
                with closing(sqlite3.connect(self.database, timeout=0.01)) as adversary:
                    with self.assertRaises(sqlite3.OperationalError):
                        adversary.execute(
                            "CREATE TRIGGER raced_wal_registry_trigger "
                            "AFTER UPDATE ON registry_state BEGIN SELECT 1; END"
                        )

        with patch.object(
            ProjectRegistryStore,
            "_validate_registry_trigger_inventory",
            side_effect=verify_exclusion,
        ):
            ProjectRegistryStore(self.database, self.snapshot)

        self.assertTrue(attempted)
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                    "AND name='raced_wal_registry_trigger'"
                ).fetchone()
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "wal",
            )

    def test_post_rename_directory_fsync_failure_recovers_committed_operation(self):
        original_fsync = os.fsync
        calls = 0

        def fail_directory_fsync(descriptor):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError(errno.EIO, "simulated directory fsync failure after rename")
            return original_fsync(descriptor)

        with patch(
            "paper_factory.project_registry_store.os.fsync",
            side_effect=fail_directory_fsync,
        ):
            with self.assertRaises(SnapshotRecoveryError):
                self.store.apply(
                    self.candidate,
                    expected_version=self.initial.version,
                    operation_id="post-rename-directory-fsync-recovery",
                )

        # The file fsync and atomic rename completed; only directory-entry
        # durability was unavailable. The SQLite CAS and receipt must already
        # be committed, and a same-ID retry must repair/verify the snapshot.
        self.assertEqual(calls, 2)
        expected_payload = canonical_registry_bytes(self.candidate)
        self.assertEqual(self.snapshot.read_bytes(), expected_payload)
        with closing(sqlite3.connect(self.database)) as connection:
            state = connection.execute(
                "SELECT payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            self.assertEqual(bytes(state[0]), expected_payload)
            self.assertEqual(state[1], hashlib.sha256(expected_payload).hexdigest())
            receipt = connection.execute(
                "SELECT result_payload, result_version FROM registry_operations "
                "WHERE operation_id = ?",
                ("post-rename-directory-fsync-recovery",),
            ).fetchone()
            self.assertIsNotNone(receipt)
            self.assertEqual(bytes(receipt[0]), expected_payload)
            self.assertEqual(receipt[1], state[1])

        replay = self.store.apply(
            self.candidate,
            expected_version=self.initial.version,
            operation_id="post-rename-directory-fsync-recovery",
        )
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.version, hashlib.sha256(expected_payload).hexdigest())
        self.assertEqual(replay.registry, self.candidate)
        self.assertEqual(self.snapshot.read_bytes(), expected_payload)


if __name__ == "__main__":
    unittest.main()
