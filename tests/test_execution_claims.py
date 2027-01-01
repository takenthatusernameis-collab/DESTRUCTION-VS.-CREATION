"""Regression tests for durable single-flight execution claims."""

from contextlib import closing
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

import paper_factory.execution_claims as execution_claims_module
from paper_factory.execution_claims import (
    ClaimConflictError,
    ClaimOperationConflictError,
    ClaimTransitionError,
    ExecutionClaimError,
    ExecutionLedger,
    ExecutionRecord,
)
from paper_factory.project_registry import transition_project
from _project_registry_fixtures import registry_with_active_project
from paper_factory.project_registry_store import ProjectRegistryStore, registry_version


ROOT = Path(__file__).resolve().parents[1]
REGISTRY = registry_with_active_project(
    json.loads((ROOT / "PROJECT_REGISTRY.json").read_text(encoding="utf-8"))
)
# Keep execution-claim mechanics tests independent of operational registry
# refreshes. Their deliberately fixed event timestamps are relative to this
# immutable fixture generation time, not the current project-index timestamp.
TEST_GENERATION_TIME = "2026-12-27T01:43:30Z"
REGISTRY["generated_at_utc"] = TEST_GENERATION_TIME
for _project in REGISTRY["projects"]:
    _project["updated_at_utc"] = TEST_GENERATION_TIME
    _project["last_progress_at_utc"] = TEST_GENERATION_TIME
PROJECT_ID = next(p["project_id"] for p in REGISTRY["projects"] if p["status"] == "ACTIVE")
T0 = "2026-12-27T02:00:00Z"


class HostileInt(int):
    """Integer subclass whose comparisons must never run during validation."""

    def __lt__(self, other):
        raise AssertionError("hostile integer comparison executed")

    def __le__(self, other):
        raise AssertionError("hostile integer comparison executed")

    def __ge__(self, other):
        raise AssertionError("hostile integer comparison executed")

    def __gt__(self, other):
        raise AssertionError("hostile integer comparison executed")


class HostileFloat(float):
    """Float subclass whose conversion/comparisons must never run during validation."""

    def __float__(self):
        raise AssertionError("hostile float conversion executed")

    def __le__(self, other):
        raise AssertionError("hostile float comparison executed")

    def __gt__(self, other):
        raise AssertionError("hostile float comparison executed")



class HostileString(str):
    def strip(self, *args, **kwargs):
        raise AssertionError("hostile string strip executed")
    def endswith(self, *args, **kwargs):
        raise AssertionError("hostile string endswith executed")

class HostileList(list):
    def __bool__(self):
        raise AssertionError("hostile evidence-list truthiness executed")


class ExecutionLedgerTests(unittest.TestCase):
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
            "paper_factory.execution_claims.sqlite3.connect",
            return_value=connection,
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "simulated connection setup failure"
            ):
                self.ledger._connect()

        self.assertTrue(connection.closed)
        self.assertEqual(
            connection.statements,
            [
                "PRAGMA busy_timeout = %d" % int(self.ledger.timeout_seconds * 1000),
                "PRAGMA foreign_keys = ON",
            ],
        )

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.database = Path(self.temp.name) / "executions.sqlite3"
        self.snapshot = Path(self.temp.name) / "PROJECT_REGISTRY.json"
        self.registry_store = ProjectRegistryStore(self.database, self.snapshot)
        self.registry_store.load(REGISTRY)
        self.ledger = ExecutionLedger(self.database)
        self.version = registry_version(REGISTRY)

    def claim(self, *, operation_id="claim-1", lease_seconds=10, owner_role="research"):
        return self.ledger.claim(
            REGISTRY,
            expected_registry_version=self.version,
            project_id=PROJECT_ID,
            operation_id=operation_id,
            owner_role=owner_role,
            now_utc=T0,
            lease_seconds=lease_seconds,
        )

    def test_execution_ledger_subclass_creation_is_rejected_before_weak_key_registry_access(self):
        alternate_path = Path(self.temp.name) / "subclass-executions.sqlite3"
        existing_hash = hash(self.ledger)

        with self.assertRaisesRegex(TypeError, "does not support subclassing"):
            class EqualLedger(ExecutionLedger):
                def __init__(self, database_path):
                    pass

                def __eq__(self, other):
                    return True

                def __hash__(self):
                    return existing_hash

        with self.assertRaisesRegex(TypeError, "does not support subclassing"):
            class UnhashableLedger(ExecutionLedger):
                __hash__ = None

        class HashTrap:
            def __hash__(self):
                raise AssertionError("weak-key hashing must not execute")

            def __eq__(self, other):
                raise AssertionError("weak-key equality must not execute")

        for probe in (HashTrap(), []):
            for property_name in ("database_path", "timeout_seconds", "max_active_tasks"):
                with self.subTest(property=property_name, probe_type=type(probe).__name__):
                    descriptor = getattr(ExecutionLedger, property_name)
                    with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                        descriptor.fget(probe)

        self.assertFalse(alternate_path.exists())
        self.assertEqual(self.ledger.database_path, self.database)
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_execution_identity_registry_survives_post_init_class_reassignment(self):
        alternate_path = Path(self.temp.name) / "identity-peer.sqlite3"
        snapshot = Path(self.temp.name) / "identity-peer-registry.json"
        ProjectRegistryStore(alternate_path, snapshot).load(REGISTRY)
        alternate = ExecutionLedger(
            alternate_path, timeout_seconds=7.0, max_active_tasks=2
        )

        class HostileLayout:
            def __hash__(self):
                return hash(alternate)

            def __eq__(self, other):
                return True

        self.ledger.__class__ = HostileLayout
        self.assertEqual(hash(self.ledger), hash(alternate))
        self.assertTrue(self.ledger == alternate)
        for property_name in ("database_path", "timeout_seconds", "max_active_tasks"):
            with self.subTest(property=property_name):
                with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                    getattr(ExecutionLedger, property_name).fget(self.ledger)
        self.assertEqual(alternate.database_path, alternate_path)
        self.assertEqual(alternate.timeout_seconds, 7.0)
        self.assertEqual(alternate.max_active_tasks, 2)
        self.ledger.__class__ = ExecutionLedger
        self.assertEqual(self.ledger.database_path, self.database)
        self.assertEqual(self.ledger.timeout_seconds, 30.0)
        self.assertEqual(self.ledger.max_active_tasks, 1)
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with closing(alternate._connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_execution_identity_properties_reject_class_reassignment_during_lock_wait(self):
        alternate_path = Path(self.temp.name) / "identity-peer.sqlite3"
        snapshot = Path(self.temp.name) / "identity-peer-registry.json"
        ProjectRegistryStore(alternate_path, snapshot).load(REGISTRY)
        alternate = ExecutionLedger(
            alternate_path, timeout_seconds=7.0, max_active_tasks=2
        )

        class HostileLayout:
            pass

        for property_name in ("database_path", "timeout_seconds", "max_active_tasks"):
            with self.subTest(property=property_name):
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

                def read_property():
                    try:
                        outcomes.append(getattr(self.ledger, property_name))
                    except BaseException as exc:
                        outcomes.append(exc)

                with patch.object(
                    execution_claims_module,
                    "_EXECUTION_LEDGER_IDENTITY_LOCK",
                    PausingLock(),
                ):
                    worker = threading.Thread(target=read_property)
                    worker.start()
                    try:
                        self.assertTrue(entered.wait(timeout=2))
                        self.ledger.__class__ = HostileLayout
                    finally:
                        release.set()
                        worker.join(timeout=2)
                        self.ledger.__class__ = ExecutionLedger

                self.assertFalse(worker.is_alive())
                self.assertEqual(len(outcomes), 1)
                self.assertIsInstance(outcomes[0], TypeError)
                self.assertIn("does not support subclassing", str(outcomes[0]))

        self.assertEqual(self.ledger.database_path, self.database)
        self.assertEqual(self.ledger.timeout_seconds, 30.0)
        self.assertEqual(self.ledger.max_active_tasks, 1)
        self.assertEqual(alternate.database_path, alternate_path)
        self.assertEqual(alternate.timeout_seconds, 7.0)
        self.assertEqual(alternate.max_active_tasks, 2)
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with closing(alternate._connect()) as connection:
            self.assertEqual(connection.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_constructor_rechecks_exact_class_after_identity_lock_wait(self):
        ledger = ExecutionLedger.__new__(ExecutionLedger)
        database = Path(self.temp.name) / "constructor-race-executions.sqlite3"
        entered = threading.Event()
        release = threading.Event()
        outcomes = []
        hostile_initializers = []

        class PausingLock:
            def __enter__(self):
                entered.set()
                if not release.wait(timeout=2):
                    raise AssertionError("constructor identity lock was not released")
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        class HostileLayout:
            def _initialize(self):
                hostile_initializers.append(True)

        def initialize():
            try:
                ledger.__init__(database)
                outcomes.append("initialized")
            except BaseException as exc:
                outcomes.append(exc)

        with patch.object(
            execution_claims_module,
            "_EXECUTION_LEDGER_IDENTITY_LOCK",
            PausingLock(),
        ):
            worker = threading.Thread(target=initialize)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                ledger.__class__ = HostileLayout
            finally:
                release.set()
                worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        ledger.__class__ = ExecutionLedger
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], TypeError)
        self.assertIn("does not support subclassing", str(outcomes[0]))
        self.assertEqual(hostile_initializers, [])
        self.assertFalse(database.exists())
        with self.assertRaisesRegex(
            ExecutionClaimError, "identity is not initialized"
        ):
            _ = ledger.database_path

        # A rejected race must not poison the one-time initialization reservation.
        ledger.__init__(database)
        self.assertEqual(ledger.database_path, database)
        with closing(ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_constructor_uses_base_bootstrap_after_post_reservation_class_reassignment(self):
        ledger = ExecutionLedger.__new__(ExecutionLedger)
        database = Path(self.temp.name) / "bootstrap-race-executions.sqlite3"
        entered = threading.Event()
        release = threading.Event()
        outcomes = []
        hostile_initializers = []
        original_mkdir = execution_claims_module.Path.mkdir

        def pausing_mkdir(path, *args, **kwargs):
            if path == database.parent:
                entered.set()
                if not release.wait(timeout=2):
                    raise AssertionError("constructor bootstrap was not released")
            return original_mkdir(path, *args, **kwargs)

        class HostileLayout:
            def _initialize(self):
                hostile_initializers.append(True)

        def initialize():
            try:
                ledger.__init__(database)
                outcomes.append("initialized")
            except BaseException as exc:
                outcomes.append(exc)

        with patch.object(
            execution_claims_module.Path, "mkdir", new=pausing_mkdir
        ):
            worker = threading.Thread(target=initialize)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                ledger.__class__ = HostileLayout
            finally:
                release.set()
                worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        ledger.__class__ = ExecutionLedger
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], TypeError)
        self.assertIn("does not support subclassing", str(outcomes[0]))
        self.assertEqual(hostile_initializers, [])
        self.assertFalse(database.exists())
        with self.assertRaisesRegex(
            ExecutionClaimError, "identity is not initialized"
        ):
            _ = ledger.database_path

        ledger.__init__(database)
        self.assertEqual(ledger.database_path, database)
        with closing(ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_connect_does_not_dispatch_timeout_property_after_class_reassignment(self):
        ledger = self.ledger
        hostile_property_calls = []
        original_connect = execution_claims_module.sqlite3.connect

        class HostileLayout:
            @property
            def timeout_seconds(self):
                hostile_property_calls.append(True)
                raise AssertionError("hostile timeout property must not be dispatched")

        def connect_then_reassign(*args, **kwargs):
            connection = original_connect(*args, **kwargs)
            ledger.__class__ = HostileLayout
            return connection

        with patch.object(
            execution_claims_module.sqlite3, "connect", new=connect_then_reassign
        ):
            try:
                connection = ExecutionLedger._connect(ledger)
            finally:
                ledger.__class__ = ExecutionLedger

        with closing(connection) as opened:
            self.assertEqual(
                opened.execute("PRAGMA busy_timeout").fetchone()[0], 30000
            )
        self.assertEqual(hostile_property_calls, [])

    def test_public_read_pins_connection_factory_after_runtime_class_reassignment(self):
        record = self.claim()
        ledger = self.ledger

        class HostileLayout:
            def _connect(self):
                raise AssertionError("hostile connection factory must not be dispatched")

        ledger.__class__ = HostileLayout
        try:
            with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                ExecutionLedger.get(ledger, record.execution_id)
        finally:
            ledger.__class__ = ExecutionLedger

    def test_execution_ledger_storage_identity_cannot_be_reinitialized(self):
        original_path = self.ledger.database_path
        alternate_path = Path(self.temp.name) / "alternate-executions.sqlite3"
        with self.assertRaisesRegex(
            ExecutionClaimError, "storage identity is already initialized"
        ):
            self.ledger.__init__(
                alternate_path, timeout_seconds=1, max_active_tasks=4
            )

        self.assertEqual(self.ledger.database_path, original_path)
        self.assertEqual(self.ledger.timeout_seconds, 30.0)
        self.assertEqual(self.ledger.max_active_tasks, 1)
        self.assertFalse(alternate_path.exists())
        for attribute, value in (
            ("database_path", alternate_path),
            ("timeout_seconds", 1.0),
            ("max_active_tasks", 4),
        ):
            with self.subTest(attribute=attribute):
                with self.assertRaises(AttributeError):
                    setattr(self.ledger, attribute, value)
                with self.assertRaises(AttributeError):
                    object.__setattr__(self.ledger, attribute, value)
        # Even direct dictionary injection cannot shadow data-descriptor identity.
        self.ledger.__dict__["database_path"] = alternate_path
        self.assertEqual(self.ledger.database_path, original_path)
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_execution_ledger_rejects_reentrant_pathlike_before_callback(self):
        ledger = ExecutionLedger.__new__(ExecutionLedger)
        original_path = Path(self.temp.name) / "reentrant-original.sqlite3"
        alternate_path = Path(self.temp.name) / "reentrant" / "alternate.sqlite3"
        callback_called = False

        class ReentrantPath:
            def __fspath__(self):
                nonlocal callback_called
                callback_called = True
                ledger.__init__(alternate_path)
                return str(original_path)

        with self.assertRaisesRegex(TypeError, "built-in str or pathlib.Path"):
            ledger.__init__(ReentrantPath())

        self.assertFalse(callback_called)
        self.assertFalse(alternate_path.parent.exists())
        with self.assertRaisesRegex(
            ExecutionClaimError, "identity is not initialized"
        ):
            _ = ledger.database_path

        ledger.__init__(original_path)
        self.assertEqual(ledger.database_path, original_path)
        with closing(ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_execution_ledger_allows_only_one_concurrent_initialization(self):
        ledger = ExecutionLedger.__new__(ExecutionLedger)
        barrier = threading.Barrier(2)
        paths = (
            Path(self.temp.name) / "concurrent-executions-a.sqlite3",
            Path(self.temp.name) / "concurrent-executions-b.sqlite3",
        )

        def initialize(path):
            barrier.wait()
            try:
                ledger.__init__(path)
                return "initialized"
            except ExecutionClaimError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(initialize, paths))

        self.assertCountEqual(outcomes, ["initialized", "rejected"])
        self.assertIn(ledger.database_path, paths)
        with closing(ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0], "ok"
            )

    def test_event_lookup_indexes_bound_current_projection_query_plans(self):
        expected = {
            "latest": "execution_events_by_execution_sequence",
            "predecessor": "execution_events_by_execution_sequence",
            "recovery_origin": "execution_events_by_execution_type_sequence",
            "recovery_pair": "execution_events_by_execution_operation_type",
        }

        def query_plan(connection, sql, parameters):
            return " ".join(
                row[3] for row in connection.execute(
                    "EXPLAIN QUERY PLAN " + sql, parameters
                )
            )

        queries = {
            "latest": (
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? "
                "ORDER BY sequence DESC LIMIT 1",
                ("execution-id",),
            ),
            "predecessor": (
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND sequence < ? "
                "ORDER BY sequence DESC LIMIT 1",
                ("execution-id", 99),
            ),
            "recovery_origin": (
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND event_type = 'RECOVERED' "
                "ORDER BY sequence LIMIT 1",
                ("execution-id",),
            ),
            "recovery_pair": (
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND operation_id = ? "
                "AND event_type = 'RECOVERED'",
                ("execution-id", "operation-id"),
            ),
        }

        connection = sqlite3.connect(self.database)
        try:
            for name, (sql, parameters) in queries.items():
                with self.subTest(query=name):
                    plan = query_plan(connection, sql, parameters)
                    self.assertIn(expected[name], plan)
                    self.assertNotIn("SCAN execution_events", plan)
            for index in set(expected.values()):
                connection.execute(f"DROP INDEX {index}")
            connection.commit()
        finally:
            connection.close()

        # Existing databases are upgraded idempotently by normal initialization.
        ExecutionLedger(self.database)
        connection = sqlite3.connect(self.database)
        try:
            for name, (sql, parameters) in queries.items():
                with self.subTest(reinitialized_query=name):
                    plan = query_plan(connection, sql, parameters)
                    self.assertIn(expected[name], plan)
                    self.assertNotIn("SCAN execution_events", plan)
        finally:
            connection.close()

    def test_claim_is_durable_and_idempotent_after_restart(self):
        first = self.claim()
        restarted = ExecutionLedger(self.database)
        replay = restarted.claim(
            REGISTRY, expected_registry_version=self.version, project_id=PROJECT_ID,
            operation_id="claim-1", owner_role="research", now_utc=T0, lease_seconds=10,
        )
        self.assertEqual(first.execution_id, replay.execution_id)
        self.assertEqual(replay.status, "ACTIVE")
        self.assertEqual(len(restarted.events(first.execution_id)), 1)

    def test_retry_replays_original_receipt_after_later_transition(self):
        first = self.claim()
        self.ledger.finish(
            first.execution_id, operation_id="complete-after-claim",
            status="COMPLETED", now_utc="2026-12-27T02:00:02Z",
            evidence_refs=["tests/report.txt"],
        )

        replay = self.claim()

        self.assertEqual(replay.execution_id, first.execution_id)
        self.assertEqual(replay.status, "ACTIVE")
        self.assertEqual(self.ledger.get(first.execution_id).status, "COMPLETED")

    def test_claim_returns_its_committed_receipt_without_rereading_mutable_state(self):
        original_get = self.ledger.get

        def unexpected_reread(execution_id):
            raise AssertionError("claim must return its committed receipt, not reread state")

        self.ledger.get = unexpected_reread
        claimed = self.claim()
        self.ledger.get = original_get

        self.assertEqual(claimed.status, "ACTIVE")
        self.assertEqual(original_get(claimed.execution_id).status, "ACTIVE")

    def test_get_rejects_valid_looking_projection_tampering_against_receipt(self):
        claimed = self.claim()
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "UPDATE executions SET status='FAILED', completed_at_utc=?, "
                "evidence_refs_json='[]' WHERE execution_id=?",
                ("2026-12-27T02:00:01Z", claimed.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        # The modified row remains individually well-formed. It must still be
        # rejected because no immutable event/receipt records this transition.
        with self.assertRaisesRegex(
            ExecutionClaimError, "projection does not match its immutable receipt"
        ):
            self.ledger.get(claimed.execution_id)

    def test_get_rejects_coordinated_projection_and_receipt_lease_tampering(self):
        claimed = self.claim()
        heartbeat = self.ledger.heartbeat(
            claimed.execution_id,
            operation_id="heartbeat-1",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=10,
        )
        self.assertEqual(heartbeat.lease_expires_at_utc, "2026-12-27T02:00:15Z")

        # Simulate a database-level attacker who bypasses the receipt trigger and
        # changes both mutable copies consistently. Only the immutable heartbeat
        # request still proves the lease must expire at 02:00:15Z.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id=?",
                ("heartbeat-1",),
            ).fetchone()
            payload = json.loads(row[0])
            payload["lease_expires_at_utc"] = "2026-12-27T02:05:00Z"
            corrupted = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            connection.execute(
                "UPDATE execution_operations SET result_json=? WHERE operation_id=?",
                (corrupted, "heartbeat-1"),
            )
            connection.execute(
                "UPDATE executions SET lease_expires_at_utc=? WHERE execution_id=?",
                ("2026-12-27T02:05:00Z", claimed.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError,
            "heartbeat lease expiry does not match its immutable event",
        ):
            self.ledger.get(claimed.execution_id)

    def test_get_rejects_coordinated_projection_and_receipt_recovery_lease_tampering(self):
        claimed = self.claim(lease_seconds=5)
        recovered = self.ledger.recover(
            claimed.execution_id,
            operation_id="recover-1",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30,
            reason="Resume after the prior lease expired.",
        )
        self.assertEqual(recovered.lease_expires_at_utc, "2026-12-27T02:00:35Z")

        # A coordinated change to the mutable projection and receipt must not
        # override the lease duration recorded by the immutable RECOVERED event.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id=?",
                ("recover-1",),
            ).fetchone()
            payload = json.loads(row[0])
            payload["lease_expires_at_utc"] = "2026-12-27T02:05:00Z"
            corrupted = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            connection.execute(
                "UPDATE execution_operations SET result_json=? WHERE operation_id=?",
                (corrupted, "recover-1"),
            )
            connection.execute(
                "UPDATE executions SET lease_expires_at_utc=? WHERE execution_id=?",
                ("2026-12-27T02:05:00Z", recovered.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError,
            "execution recovery lease expiry does not match its immutable event",
        ):
            self.ledger.get(recovered.execution_id)

    def test_get_fails_closed_for_legacy_recovery_event_without_lease_evidence(self):
        claimed = self.claim(lease_seconds=5)
        recovered = self.ledger.recover(
            claimed.execution_id,
            operation_id="recover-legacy",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30,
            reason="Resume after the prior lease expired.",
        )

        # A pre-fix RECOVERED event has no immutable lease duration. Its
        # projection/receipt cannot establish the expiry independently.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            legacy_payload = json.dumps(
                {
                    "reason": "Legacy recovery event without lease evidence.",
                    "recovered_from": claimed.execution_id,
                },
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            connection.execute(
                "UPDATE execution_events SET payload_json=? WHERE execution_id=?",
                (legacy_payload, recovered.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution event payload fields are invalid"
        ):
            self.ledger.get(recovered.execution_id)

    def test_transition_rejects_projection_tampering_before_appending_event(self):
        claimed = self.claim()
        connection = sqlite3.connect(self.database)
        try:
            connection.execute(
                "UPDATE executions SET lease_expires_at_utc=? WHERE execution_id=?",
                ("2026-12-27T02:00:20Z", claimed.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "projection does not match its immutable receipt"
        ):
            self.ledger.heartbeat(
                claimed.execution_id, operation_id="tampered-heartbeat",
                now_utc="2026-12-27T02:00:01Z", lease_seconds=10,
            )
        connection = sqlite3.connect(self.database)
        try:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM execution_events WHERE execution_id=?",
                    (claimed.execution_id,),
                ).fetchone()[0],
                1,
            )
        finally:
            connection.close()

    def test_execution_record_rejects_inconsistent_persisted_state(self):
        valid = dict(
            execution_id="execution-1",
            project_id=PROJECT_ID,
            owner_role="research",
            status="ACTIVE",
            started_at_utc=T0,
            lease_expires_at_utc="2026-12-27T02:00:10Z",
            last_heartbeat_at_utc=T0,
            completed_at_utc=None,
            recovered_from_execution_id=None,
            evidence_refs=(),
        )
        ExecutionRecord(**valid)
        invalid = (
            {"status": "UNKNOWN"},
            {"lease_expires_at_utc": T0},
            {"last_heartbeat_at_utc": "2026-12-27T01:59:59Z"},
            {"completed_at_utc": "2026-12-27T02:00:01Z"},
            {"evidence_refs": ["not-a-tuple"]},
            {"recovered_from_execution_id": "execution-1"},
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                with self.assertRaises(ExecutionClaimError):
                    ExecutionRecord(**{**valid, **changes})

        completed = {
            **valid,
            "status": "COMPLETED",
            "completed_at_utc": "2026-12-27T02:00:02Z",
            "evidence_refs": ("tests/report.txt",),
        }
        ExecutionRecord(**completed)

    def test_execution_record_validation_pins_fields_after_runtime_class_reassignment(self):
        valid = dict(
            execution_id="execution-1",
            project_id=PROJECT_ID,
            owner_role="research",
            status="ACTIVE",
            started_at_utc=T0,
            lease_expires_at_utc="2026-12-27T02:00:10Z",
            last_heartbeat_at_utc=T0,
            completed_at_utc=None,
            recovered_from_execution_id=None,
            evidence_refs=(),
        )
        record = ExecutionRecord.__new__(ExecutionRecord)
        for name, value in valid.items():
            object.__setattr__(record, name, value)
        hostile_dispatches = []

        class HostileLayout:
            def __getattribute__(self, name):
                hostile_dispatches.append(name)
                raise AssertionError("hostile execution-record dispatch executed")

        original_require_text = execution_claims_module._require_text

        def reassign_after_entry_guard(value, field, *, non_empty=False):
            if field == "execution_id":
                object.__setattr__(record, "__class__", HostileLayout)
            return original_require_text(value, field, non_empty=non_empty)

        try:
            with patch.object(
                execution_claims_module,
                "_require_text",
                side_effect=reassign_after_entry_guard,
            ):
                ExecutionRecord.__post_init__(record)
            self.assertEqual(hostile_dispatches, [])
            object.__setattr__(record, "__class__", HostileLayout)
            with self.assertRaisesRegex(
                ExecutionClaimError, "must be an exact ExecutionRecord"
            ):
                ExecutionRecord.__post_init__(record)
            self.assertEqual(hostile_dispatches, [])
        finally:
            object.__setattr__(record, "__class__", ExecutionRecord)

    def test_persisted_row_normalizes_invalid_identifiers_to_domain_error(self):
        row = {
            "execution_id": "execution-1",
            "project_id": PROJECT_ID,
            "owner_role": "",
            "status": "ACTIVE",
            "started_at_utc": T0,
            "lease_expires_at_utc": "2026-12-27T02:00:10Z",
            "last_heartbeat_at_utc": T0,
            "completed_at_utc": None,
            "recovered_from_execution_id": None,
            "evidence_refs_json": "[]",
        }
        with self.assertRaisesRegex(
            ExecutionClaimError, "execution record identifiers are invalid"
        ):
            ExecutionLedger._record(row)

    def test_receipt_reconstruction_rejects_non_array_evidence_and_bad_state(self):
        payload = {
            "execution_id": "execution-1",
            "project_id": PROJECT_ID,
            "owner_role": "research",
            "status": "ACTIVE",
            "started_at_utc": T0,
            "lease_expires_at_utc": "2026-12-27T02:00:10Z",
            "last_heartbeat_at_utc": T0,
            "completed_at_utc": None,
            "recovered_from_execution_id": None,
            "evidence_refs_json": '"not-an-array"',
        }
        with self.assertRaisesRegex(
            ExecutionClaimError, "must be a JSON array"
        ):
            ExecutionLedger._record_from_receipt(json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ))

        payload["evidence_refs_json"] = "[]"
        payload["lease_expires_at_utc"] = T0
        with self.assertRaisesRegex(
            ExecutionClaimError, "timestamps are inconsistent"
        ):
            ExecutionLedger._record_from_receipt(json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ))

        valid_payload = {
            "execution_id": "execution-1",
            "project_id": PROJECT_ID,
            "owner_role": "research",
            "status": "ACTIVE",
            "started_at_utc": T0,
            "lease_expires_at_utc": "2026-12-27T02:00:10Z",
            "last_heartbeat_at_utc": T0,
            "completed_at_utc": None,
            "recovered_from_execution_id": None,
            "evidence_refs_json": "[]",
        }
        canonical = json.dumps(
            valid_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        duplicate_key_payload = canonical.replace(
            '"status":"ACTIVE"', '"status":"FAILED","status":"ACTIVE"', 1
        )
        with self.assertRaisesRegex(
            ExecutionClaimError, "duplicate JSON keys"
        ):
            ExecutionLedger._record_from_receipt(duplicate_key_payload)
        with self.assertRaisesRegex(
            ExecutionClaimError, "not canonical JSON"
        ):
            ExecutionLedger._record_from_receipt(" " + canonical)

        with self.assertRaisesRegex(
            ExecutionClaimError, "must be a JSON object"
        ):
            ExecutionLedger._record_from_receipt("[]")

    def test_operation_receipt_replay_rejects_mismatched_execution_identity(self):
        claimed = self.claim()
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id = ?",
                ("claim-1",),
            ).fetchone()
            payload = json.loads(row[0])
            payload["execution_id"] = "different-valid-looking-execution"
            corrupted = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            connection.execute(
                "UPDATE execution_operations SET result_json = ? WHERE operation_id = ?",
                (corrupted, "claim-1"),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution identity mismatch"
        ):
            self.claim()
        with self.assertRaisesRegex(
            ExecutionClaimError, "operation receipt execution identity mismatch"
        ):
            self.ledger.get(claimed.execution_id)
        connection = sqlite3.connect(self.database)
        try:
            self.assertEqual(
                connection.execute(
                    "SELECT status FROM executions WHERE execution_id=?",
                    (claimed.execution_id,),
                ).fetchone()[0],
                "ACTIVE",
            )
        finally:
            connection.close()

    def test_operation_receipts_are_immutable(self):
        claimed = self.claim()
        connection = sqlite3.connect(self.database)
        try:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "receipts are immutable"):
                connection.execute(
                    "UPDATE execution_operations SET result_json='{}' WHERE operation_id='claim-1'"
                )
            with self.assertRaisesRegex(sqlite3.IntegrityError, "receipts are immutable"):
                connection.execute(
                    "DELETE FROM execution_operations WHERE operation_id='claim-1'"
                )
        finally:
            connection.close()
        self.assertEqual(self.ledger.get(claimed.execution_id).status, "ACTIVE")

    def test_operation_id_reuse_with_different_payload_fails_closed(self):
        self.claim()
        with self.assertRaises(ClaimOperationConflictError):
            self.claim(owner_role="different-role")

    def test_stale_registry_version_fails_closed(self):
        with self.assertRaises(ClaimConflictError):
            self.ledger.claim(
                REGISTRY, expected_registry_version="0" * 64, project_id=PROJECT_ID,
                operation_id="stale", owner_role="research", now_utc=T0,
            )

    def test_claim_rechecks_current_canonical_registry_under_database_lock(self):
        changed = deepcopy(REGISTRY)
        changed["generated_at_utc"] = "2026-12-27T02:01:00Z"
        target = next(p for p in changed["projects"] if p["project_id"] == PROJECT_ID)
        target["updated_at_utc"] = "2026-12-27T02:01:00Z"
        target["last_progress_at_utc"] = "2026-12-27T02:01:00Z"
        target["next_action"] = "Changed after the caller selected this task."
        self.registry_store.apply(
            changed, expected_version=self.version, operation_id="registry-change",
        )
        with self.assertRaises(ClaimConflictError):
            self.ledger.claim(
                REGISTRY, expected_registry_version=self.version, project_id=PROJECT_ID,
                operation_id="stale-canonical", owner_role="research", now_utc=T0,
            )

    def test_execution_schema_version_is_independent_and_rejects_future_schema_before_ddl(self):
        future_db = Path(self.temp.name) / "future-execution-schema.sqlite3"
        future_snapshot = Path(self.temp.name) / "future-registry.json"
        ProjectRegistryStore(future_db, future_snapshot).load(REGISTRY)
        connection = sqlite3.connect(future_db)
        try:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                ProjectRegistryStore.SCHEMA_VERSION,
            )
            connection.execute(
                "CREATE TABLE execution_meta (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), schema_version INTEGER NOT NULL)"
            )
            connection.execute(
                "INSERT INTO execution_meta(singleton, schema_version) VALUES (1, 999)"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(ExecutionClaimError, "unsupported execution-ledger schema version: 999"):
            ExecutionLedger(future_db)
        connection = sqlite3.connect(future_db)
        try:
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self.assertIn("registry_state", tables)
            self.assertNotIn("execution_events", tables)
        finally:
            connection.close()

    def test_future_execution_schema_rejection_preserves_journal_mode_and_schema(self):
        future_db = Path(self.temp.name) / "future-execution-journal.sqlite3"
        with closing(sqlite3.connect(future_db)) as connection, connection:
            connection.execute(
                "CREATE TABLE execution_meta (singleton INTEGER PRIMARY KEY CHECK (singleton = 1), schema_version INTEGER NOT NULL)"
            )
            connection.execute(
                "INSERT INTO execution_meta(singleton, schema_version) VALUES (1, 999)"
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

        with self.assertRaisesRegex(
            ExecutionClaimError, "unsupported execution-ledger schema version: 999"
        ):
            ExecutionLedger(future_db)

        with closing(sqlite3.connect(future_db)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"execution_meta"})
        self.assertFalse(Path(f"{future_db}-wal").exists())
        self.assertFalse(Path(f"{future_db}-shm").exists())

    def test_malformed_execution_metadata_schema_is_rejected_before_wal_mutation(self):
        malformed_db = Path(self.temp.name) / "malformed-execution-metadata.sqlite3"
        with closing(sqlite3.connect(malformed_db)) as connection, connection:
            connection.execute(
                "CREATE TABLE execution_meta (singleton INTEGER, schema_version INTEGER NOT NULL)"
            )
            connection.executemany(
                "INSERT INTO execution_meta(singleton, schema_version) VALUES (?, ?)",
                [(1, 1), (2, 1)],
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution-ledger metadata schema is incomplete or invalid"
        ):
            ExecutionLedger(malformed_db)

        with closing(sqlite3.connect(malformed_db)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            self.assertEqual(
                connection.execute(
                    "SELECT singleton, schema_version FROM execution_meta ORDER BY rowid"
                ).fetchall(),
                [(1, 1), (2, 1)],
            )
            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"execution_meta"})
        self.assertFalse(Path(f"{malformed_db}-wal").exists())
        self.assertFalse(Path(f"{malformed_db}-shm").exists())

    def test_missing_singleton_check_is_rejected_before_wal_mutation(self):
        malformed_definitions = {
            "missing_check": (
                "CREATE TABLE execution_meta ("
                "singleton INTEGER PRIMARY KEY, schema_version INTEGER NOT NULL)"
            ),
            "comment_spoof": (
                "CREATE TABLE execution_meta ("
                "singleton INTEGER PRIMARY KEY /* CHECK (singleton = 1) */, "
                "schema_version INTEGER NOT NULL)"
            ),
        }
        for label, definition in malformed_definitions.items():
            with self.subTest(definition=label):
                malformed_db = Path(self.temp.name) / f"missing-singleton-check-{label}.sqlite3"
                with closing(sqlite3.connect(malformed_db)) as connection, connection:
                    connection.execute(definition)
                    connection.execute(
                        "INSERT INTO execution_meta(singleton, schema_version) VALUES (1, 1)"
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
                    )

                with self.assertRaisesRegex(
                    ExecutionClaimError,
                    "execution-ledger metadata schema is incomplete or invalid",
                ):
                    ExecutionLedger(malformed_db)

                with closing(sqlite3.connect(malformed_db)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
                    )
                    self.assertEqual(
                        connection.execute(
                            "SELECT singleton, schema_version FROM execution_meta"
                        ).fetchall(),
                        [(1, 1)],
                    )
                    tables = {
                        row[0] for row in connection.execute(
                            "SELECT name FROM sqlite_master WHERE type='table' "
                            "AND name NOT LIKE 'sqlite_%'"
                        )
                    }
                    self.assertEqual(tables, {"execution_meta"})
                self.assertFalse(Path(f"{malformed_db}-wal").exists())
                self.assertFalse(Path(f"{malformed_db}-shm").exists())

    def test_active_task_limit_is_persisted_and_cannot_drift_between_workers(self):
        with self.assertRaisesRegex(ExecutionClaimError, "already configured as 1"):
            ExecutionLedger(self.database, max_active_tasks=2)

    def test_claim_cannot_be_backdated_before_registry_generation(self):
        with self.assertRaises(ClaimTransitionError):
            self.ledger.claim(
                REGISTRY, expected_registry_version=self.version, project_id=PROJECT_ID,
                operation_id="backdated", owner_role="research",
                now_utc="2026-12-27T01:43:29Z",
            )

    def test_invalid_active_task_limits_are_rejected_before_database_creation(self):
        for index, value in enumerate((True, False, 0, -1, 1.5, "1", None)):
            with self.subTest(value=value):
                path = Path(self.temp.name) / f"invalid-limit-{index}.sqlite3"
                with self.assertRaises(ValueError):
                    ExecutionLedger(path, max_active_tasks=value)
                self.assertFalse(path.exists())

    def test_concurrent_first_initialization_is_race_safe(self):
        database = Path(self.temp.name) / "fresh-shared.sqlite3"
        snapshot = Path(self.temp.name) / "fresh-PROJECT_REGISTRY.json"
        ProjectRegistryStore(database, snapshot).load(REGISTRY)
        barrier = threading.Barrier(2)
        ledgers = []
        errors = []
        lock = threading.Lock()

        def initialize():
            barrier.wait()
            try:
                ledger = ExecutionLedger(database)
                with lock:
                    ledgers.append(ledger)
            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=initialize) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)

        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])
        self.assertEqual(len(ledgers), 2)

    def test_global_single_flight_limit_rejects_second_claim(self):
        self.claim()
        with self.assertRaises(ClaimConflictError):
            self.claim(operation_id="claim-2")

    def test_ineligible_project_cannot_be_claimed(self):
        blocked = next(p["project_id"] for p in REGISTRY["projects"] if p["status"] == "BLOCKED")
        with self.assertRaises(ClaimTransitionError):
            self.ledger.claim(
                REGISTRY, expected_registry_version=self.version, project_id=blocked,
                operation_id="blocked", owner_role="research", now_utc=T0,
            )

    def test_expired_lease_cannot_be_heartbeated_or_completed(self):
        execution = self.claim(lease_seconds=5)
        with self.assertRaises(ClaimTransitionError):
            self.ledger.heartbeat(
                execution.execution_id, operation_id="late-heartbeat",
                now_utc="2026-12-27T02:00:05Z", lease_seconds=5,
            )
        with self.assertRaises(ClaimTransitionError):
            self.ledger.finish(
                execution.execution_id, operation_id="late-complete", status="COMPLETED",
                now_utc="2026-12-27T02:00:05Z", evidence_refs=["tests/report.txt"],
            )

    def test_heartbeat_extends_lease_and_rejects_time_regression(self):
        execution = self.claim()
        updated = self.ledger.heartbeat(
            execution.execution_id, operation_id="heartbeat-1",
            now_utc="2026-12-27T02:00:03Z", lease_seconds=20, progress="tests passed",
        )
        self.assertEqual(updated.lease_expires_at_utc, "2026-12-27T02:00:23Z")
        with self.assertRaises(ClaimTransitionError):
            self.ledger.heartbeat(
                execution.execution_id, operation_id="heartbeat-older",
                now_utc="2026-12-27T02:00:02Z", lease_seconds=20,
            )

    def test_recovery_expires_old_attempt_and_preserves_linked_new_attempt(self):
        old = self.claim(lease_seconds=5)
        recovered = self.ledger.recover(
            old.execution_id, operation_id="recover-1", owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z", lease_seconds=30,
            reason="Prior worker lease expired; resume from durable handoff.",
        )
        self.assertNotEqual(old.execution_id, recovered.execution_id)
        self.assertEqual(recovered.status, "ACTIVE")
        self.assertEqual(recovered.recovered_from_execution_id, old.execution_id)
        self.assertEqual(self.ledger.get(old.execution_id).status, "EXPIRED")
        self.assertEqual(
            [event["event_type"] for event in self.ledger.events(old.execution_id)],
            ["CLAIMED", "EXPIRED_FOR_RECOVERY"],
        )
        self.assertEqual(
            [event["event_type"] for event in self.ledger.events(recovered.execution_id)],
            ["RECOVERED"],
        )

    def test_recovery_before_expiry_is_rejected(self):
        old = self.claim(lease_seconds=10)
        with self.assertRaises(ClaimTransitionError):
            self.ledger.recover(
                old.execution_id, operation_id="early-recover", owner_role="recovery",
                now_utc="2026-12-27T02:00:09Z", reason="Too early.",
            )

    def test_recovery_rejects_project_that_became_blocked(self):
        old = self.claim(lease_seconds=5)
        blocked = transition_project(
            REGISTRY, PROJECT_ID, "BLOCKED", at_utc="2026-12-27T02:00:06Z",
            blocker="A required external dependency failed.",
            independent_work="Preserve evidence and continue unrelated validation.",
        )
        self.registry_store.apply(
            blocked, expected_version=self.version, operation_id="block-before-recovery",
        )

        with self.assertRaisesRegex(ClaimTransitionError, "no longer eligible"):
            self.ledger.recover(
                old.execution_id, operation_id="recover-blocked", owner_role="recovery",
                now_utc="2026-12-27T02:00:10Z", reason="Lease expired; revalidate before retry.",
            )

        self.assertEqual(self.ledger.get(old.execution_id).status, "ACTIVE")
        self.assertEqual(
            [event["event_type"] for event in self.ledger.events(old.execution_id)],
            ["CLAIMED"],
        )

    def test_recovery_rejects_project_with_uncompleted_dependency(self):
        old = self.claim(lease_seconds=5)
        changed = deepcopy(REGISTRY)
        changed["generated_at_utc"] = "2026-12-27T02:00:06Z"
        target = next(p for p in changed["projects"] if p["project_id"] == PROJECT_ID)
        target["updated_at_utc"] = "2026-12-27T02:00:06Z"
        blocked_dependency = next(
            p for p in changed["projects"] if p["status"] == "BLOCKED"
        )
        target["dependencies"] = [blocked_dependency["project_id"]]
        self.registry_store.apply(
            changed, expected_version=self.version, operation_id="dependency-before-recovery",
        )

        with self.assertRaisesRegex(ClaimTransitionError, "dependencies are not all completed"):
            self.ledger.recover(
                old.execution_id, operation_id="recover-unready-dependency",
                owner_role="recovery", now_utc="2026-12-27T02:00:10Z",
                reason="Lease expired; dependency must be rechecked.",
            )

        self.assertEqual(self.ledger.get(old.execution_id).status, "ACTIVE")
        self.assertEqual(len(self.ledger.events(old.execution_id)), 1)

    def test_failed_or_blocked_execution_requires_a_reason(self):
        execution = self.claim()
        for status in ("FAILED", "BLOCKED"):
            with self.subTest(status=status):
                with self.assertRaisesRegex(ValueError, "requires a non-empty reason"):
                    self.ledger.finish(
                        execution.execution_id, operation_id=f"no-reason-{status}",
                        status=status, now_utc="2026-12-27T02:00:02Z",
                    )

    def test_finish_snapshots_mutable_evidence_refs_before_transition(self):
        execution = self.claim()
        evidence_refs = ["reports/original.txt"]
        captured = {}

        def capture_transition(
            ledger, execution_id, operation_id, request, now_utc, event_type,
            values, *, require_unexpired=False,
        ):
            captured["request"] = request
            captured["operation_id"] = operation_id
            captured["event_type"] = event_type
            captured["require_unexpired"] = require_unexpired
            # Simulate caller mutation after finish() has prepared its request
            # but before the transition serializes the projection value.
            evidence_refs[:] = ["reports/substituted.txt"]
            return values({
                "lease_expires_at_utc": "2026-12-27T02:00:10Z",
                "last_heartbeat_at_utc": "2026-12-27T02:00:00Z",
            })

        with patch.object(ExecutionLedger, "_transition", new=capture_transition):
            result = self.ledger.finish(
                execution.execution_id,
                operation_id="finish-evidence-snapshot",
                status="COMPLETED",
                now_utc="2026-12-27T02:00:02Z",
                evidence_refs=evidence_refs,
            )

        self.assertEqual(evidence_refs, ["reports/substituted.txt"])
        self.assertEqual(captured["request"]["evidence_refs"], ["reports/original.txt"])
        self.assertEqual(captured["operation_id"], "finish-evidence-snapshot")
        self.assertEqual(captured["event_type"], "COMPLETED")
        self.assertTrue(captured["require_unexpired"])
        self.assertEqual(json.loads(result[4]), ["reports/original.txt"])

    def test_finish_is_terminal_and_event_history_is_append_only(self):
        execution = self.claim()
        with self.assertRaisesRegex(ValueError, "requires at least one evidence reference"):
            self.ledger.finish(
                execution.execution_id, operation_id="complete-no-evidence",
                status="COMPLETED", now_utc="2026-12-27T02:00:02Z",
            )
        completed = self.ledger.finish(
            execution.execution_id, operation_id="complete-1", status="COMPLETED",
            now_utc="2026-12-27T02:00:02Z", evidence_refs=["tests/report.txt"],
        )
        self.assertEqual(completed.status, "COMPLETED")
        self.assertEqual(completed.completed_at_utc, "2026-12-27T02:00:02Z")
        self.assertEqual(completed.evidence_refs, ("tests/report.txt",))
        with self.assertRaises(ClaimTransitionError):
            self.ledger.finish(
                execution.execution_id, operation_id="complete-again", status="COMPLETED",
                now_utc="2026-12-27T02:00:03Z", evidence_refs=["tests/report.txt"],
            )
        connection = sqlite3.connect(self.database)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE execution_events SET event_type='TAMPERED' WHERE execution_id=?",
                    (execution.execution_id,),
                )
        finally:
            connection.close()

    def test_current_and_event_readers_reject_historical_payload_receipt_mismatch(self):
        execution = self.claim(operation_id="history-receipt-claim")
        self.ledger.heartbeat(
            execution.execution_id, operation_id="history-receipt-heartbeat",
            now_utc="2026-12-27T02:00:02Z",
        )
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            row = connection.execute(
                "SELECT payload_json FROM execution_events "
                "WHERE execution_id=? AND event_type='CLAIMED'",
                (execution.execution_id,),
            ).fetchone()
            payload = json.loads(row[0])
            payload["project_id"] = "different-but-well-formed-project"
            connection.execute(
                "UPDATE execution_events SET payload_json=? "
                "WHERE execution_id=? AND event_type='CLAIMED'",
                (
                    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    execution.execution_id,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        # Current projection reads must reject historical request tampering too.
        for read in (
            lambda: self.ledger.get(execution.execution_id),
            lambda: self.ledger.events(execution.execution_id),
        ):
            with self.assertRaisesRegex(
                ExecutionClaimError,
                "request hash does not match its immutable operation receipt",
            ):
                read()

    def test_current_and_event_readers_reject_historical_receipt_state_substitution(self):
        execution = self.claim(operation_id="history-state-claim")
        self.ledger.heartbeat(
            execution.execution_id, operation_id="history-state-heartbeat-1",
            now_utc="2026-12-27T02:00:02Z",
        )
        self.ledger.heartbeat(
            execution.execution_id, operation_id="history-state-heartbeat-2",
            now_utc="2026-12-27T02:00:04Z",
        )

        # The first heartbeat receipt is historical: the latest projection and
        # latest receipt remain valid, so only predecessor-state reconciliation
        # can detect a substituted project identity in that old snapshot.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id=?",
                ("history-state-heartbeat-1",),
            ).fetchone()
            payload = json.loads(row[0])
            payload["project_id"] = "substituted-but-valid-project"
            connection.execute(
                "UPDATE execution_operations SET result_json=? WHERE operation_id=?",
                (
                    json.dumps(
                        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ),
                    "history-state-heartbeat-1",
                ),
            )
            connection.commit()
        finally:
            connection.close()

        # Current projection reads must also validate the latest heartbeat
        # transition against its predecessor receipt, not just the latest result.
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "does not preserve prior execution state",
        ):
            self.ledger.get(execution.execution_id)
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "does not preserve prior execution state",
        ):
            self.ledger.events(execution.execution_id)

    def test_event_reader_binds_recovery_pair_to_immutable_receipt(self):
        old = self.claim(
            operation_id="recovery-history-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id, operation_id="recovery-history-operation",
            owner_role="recovery", now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30, reason="Lease expired; resume safely.",
        )
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            row = connection.execute(
                "SELECT payload_json FROM execution_events "
                "WHERE execution_id=? AND event_type='EXPIRED_FOR_RECOVERY'",
                (old.execution_id,),
            ).fetchone()
            payload = json.loads(row[0])
            payload["reason"] = "Substituted recovery reason."
            connection.execute(
                "UPDATE execution_events SET payload_json=? "
                "WHERE execution_id=? AND event_type='EXPIRED_FOR_RECOVERY'",
                (
                    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    old.execution_id,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "recovery event pair is inconsistent"
        ):
            self.ledger.events(old.execution_id)
        with self.assertRaisesRegex(
            ExecutionClaimError, "recovery event pair is inconsistent"
        ):
            self.ledger.events(replacement.execution_id)

    def test_get_rejects_events_before_recovery_origin(self):
        old = self.claim(
            operation_id="recovery-origin-order-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id,
            operation_id="recovery-origin-order-operation",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30,
            reason="Lease expired; resume safely.",
        )
        self.ledger.heartbeat(
            replacement.execution_id,
            operation_id="recovery-origin-order-heartbeat",
            now_utc="2026-12-27T02:00:10Z",
            lease_seconds=30,
        )

        # A recovered execution must begin with its RECOVERED event. Move that
        # event later and insert an earlier forged event while preserving the
        # valid latest heartbeat and recovery receipts.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            recovery_sequence = connection.execute(
                "SELECT sequence FROM execution_events "
                "WHERE execution_id=? AND event_type='RECOVERED'",
                (replacement.execution_id,),
            ).fetchone()[0]
            heartbeat_sequence = connection.execute(
                "SELECT sequence FROM execution_events "
                "WHERE execution_id=? AND event_type='HEARTBEAT'",
                (replacement.execution_id,),
            ).fetchone()[0]
            connection.execute(
                "UPDATE execution_events SET sequence=? WHERE sequence=?",
                (recovery_sequence + 3, heartbeat_sequence),
            )
            connection.execute(
                "UPDATE execution_events SET sequence=? "
                "WHERE execution_id=? AND event_type='RECOVERED'",
                (recovery_sequence + 2, replacement.execution_id),
            )
            forged_payload = {
                "kind": "heartbeat",
                "execution_id": replacement.execution_id,
                "now_utc": "2026-12-27T02:00:06Z",
                "lease_seconds": 30,
                "progress": "forged event before recovery origin",
            }
            connection.execute(
                "INSERT INTO execution_events "
                "(sequence, execution_id, operation_id, event_type, occurred_at_utc, payload_json) "
                "VALUES (?, ?, ?, 'HEARTBEAT', ?, ?)",
                (
                    recovery_sequence + 1,
                    replacement.execution_id,
                    "forged-pre-recovery-event",
                    forged_payload["now_utc"],
                    json.dumps(forged_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError,
            "recovered execution has events before its recovery origin",
        ):
            self.ledger.get(replacement.execution_id)

    def test_get_rejects_recovery_pair_reason_substitution(self):
        old = self.claim(
            operation_id="recovery-get-reason-claim", lease_seconds=5,
        )
        self.ledger.recover(
            old.execution_id, operation_id="recovery-get-reason-operation",
            owner_role="recovery", now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30, reason="Lease expired; resume safely.",
        )

        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            row = connection.execute(
                "SELECT payload_json FROM execution_events "
                "WHERE event_type='RECOVERED' AND operation_id=?",
                ("recovery-get-reason-operation",),
            ).fetchone()
            payload = json.loads(row[0])
            payload["reason"] = "Substituted recovery reason."
            connection.execute(
                "UPDATE execution_events SET payload_json=? "
                "WHERE event_type='RECOVERED' AND operation_id=?",
                (
                    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    "recovery-get-reason-operation",
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution recovery event pair is inconsistent"
        ):
            self.ledger.get(old.execution_id)

    def test_get_rejects_recovery_receipt_lease_mismatch(self):
        old = self.claim(
            operation_id="recovery-get-lease-claim", lease_seconds=5,
        )
        self.ledger.recover(
            old.execution_id, operation_id="recovery-get-lease-operation",
            owner_role="recovery", now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30, reason="Lease expired; resume safely.",
        )

        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id=?",
                ("recovery-get-lease-operation",),
            ).fetchone()
            receipt = json.loads(row[0])
            receipt["lease_expires_at_utc"] = "2026-12-27T02:00:36Z"
            connection.execute(
                "UPDATE execution_operations SET result_json=? WHERE operation_id=?",
                (
                    json.dumps(receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    "recovery-get-lease-operation",
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "recovery operation receipt does not match its event"
        ):
            self.ledger.get(old.execution_id)

    def test_recovery_rejects_active_receipt_with_terminal_evidence(self):
        old = self.claim(
            operation_id="recovery-active-evidence-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id, operation_id="recovery-active-evidence-operation",
            owner_role="recovery", now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30, reason="Lease expired; resume safely.",
        )

        # Simulate coordinated corruption of the immutable receipt and mutable
        # projection. Both agree, but ACTIVE executions must never carry
        # terminal evidence references.
        forged_refs_json = '["tests/forged-terminal-evidence.json"]'
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id=?",
                ("recovery-active-evidence-operation",),
            ).fetchone()
            receipt = json.loads(row[0])
            receipt["evidence_refs_json"] = forged_refs_json
            connection.execute(
                "UPDATE execution_operations SET result_json=? WHERE operation_id=?",
                (
                    json.dumps(
                        receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ),
                    "recovery-active-evidence-operation",
                ),
            )
            connection.execute(
                "UPDATE executions SET evidence_refs_json=? WHERE execution_id=?",
                (forged_refs_json, replacement.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        readers = (
            lambda: self.ledger.get(old.execution_id),
            lambda: self.ledger.get(replacement.execution_id),
            lambda: self.ledger.events(old.execution_id),
            lambda: self.ledger.events(replacement.execution_id),
        )
        for read in readers:
            with self.assertRaisesRegex(
                ExecutionClaimError,
                "active execution record cannot contain terminal evidence references",
            ):
                read()

    def test_get_rejects_latest_heartbeat_request_hash_tampering(self):
        execution = self.claim(
            operation_id="get-heartbeat-request-hash-claim", lease_seconds=10,
        )
        self.ledger.heartbeat(
            execution.execution_id,
            operation_id="get-heartbeat-request-hash-heartbeat",
            now_utc="2026-12-27T02:00:02Z",
            lease_seconds=10,
        )

        # The projection and receipt result remain equal; only the immutable
        # operation hash is corrupted after bypassing its database trigger.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            connection.execute(
                "UPDATE execution_operations SET request_hash=? WHERE operation_id=?",
                ("0" * 64, "get-heartbeat-request-hash-heartbeat"),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError,
            "execution event request hash does not match its immutable operation receipt",
        ):
            self.ledger.get(execution.execution_id)

    def test_expired_recovered_projection_rejects_historical_heartbeat_hash_tampering(self):
        old = self.claim(
            operation_id="expired-history-hash-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id,
            operation_id="expired-history-hash-first-recovery",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30,
            reason="First recovery.",
        )
        self.ledger.heartbeat(
            replacement.execution_id,
            operation_id="expired-history-hash-heartbeat",
            now_utc="2026-12-27T02:00:10Z",
            lease_seconds=5,
        )
        self.ledger.recover(
            replacement.execution_id,
            operation_id="expired-history-hash-second-recovery",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:16Z",
            lease_seconds=30,
            reason="Second recovery.",
        )

        # The old replacement now has an EXPIRED_FOR_RECOVERY tail. Corrupt
        # only an earlier HEARTBEAT receipt hash; the origin pair remains valid.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            connection.execute(
                "UPDATE execution_operations SET request_hash=? WHERE operation_id=?",
                ("0" * 64, "expired-history-hash-heartbeat"),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError,
            "execution event request hash does not match its immutable operation receipt",
        ):
            self.ledger.get(replacement.execution_id)

    def test_get_rejects_historical_heartbeat_request_hash_tampering(self):
        execution = self.claim(
            operation_id="get-historical-heartbeat-hash-claim", lease_seconds=10,
        )
        self.ledger.heartbeat(
            execution.execution_id,
            operation_id="get-historical-heartbeat-hash-first",
            now_utc="2026-12-27T02:00:02Z",
            lease_seconds=10,
        )
        self.ledger.heartbeat(
            execution.execution_id,
            operation_id="get-historical-heartbeat-hash-second",
            now_utc="2026-12-27T02:00:04Z",
            lease_seconds=10,
        )

        # Keep the historical event and result intact; corrupt only its
        # immutable request hash. The latest transition still appears valid.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            connection.execute(
                "UPDATE execution_operations SET request_hash=? WHERE operation_id=?",
                ("0" * 64, "get-historical-heartbeat-hash-first"),
            )
            connection.commit()
        finally:
            connection.close()

        for read in (
            lambda: self.ledger.get(execution.execution_id),
            lambda: self.ledger.events(execution.execution_id),
        ):
            with self.assertRaisesRegex(
                ExecutionClaimError,
                "execution event request hash does not match its immutable operation receipt",
            ):
                read()

    def test_recovery_readers_reject_predecessor_request_hash_tampering(self):
        old = self.claim(
            operation_id="recovery-predecessor-hash-claim", lease_seconds=5,
        )
        self.ledger.heartbeat(
            old.execution_id,
            operation_id="recovery-predecessor-hash-heartbeat",
            now_utc="2026-12-27T02:00:02Z",
            lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id,
            operation_id="recovery-predecessor-hash-operation",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:07Z",
            lease_seconds=30,
            reason="Lease expired; resume safely.",
        )

        # A database-level mutation can bypass immutable triggers. The
        # predecessor record remains valid, but its request hash no longer
        # authenticates the HEARTBEAT event that produced it.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            connection.execute(
                "UPDATE execution_operations SET request_hash=? WHERE operation_id=?",
                ("0" * 64, "recovery-predecessor-hash-heartbeat"),
            )
            connection.commit()
        finally:
            connection.close()

        readers = (
            lambda: self.ledger.get(old.execution_id),
            lambda: self.ledger.get(replacement.execution_id),
            lambda: self.ledger.events(old.execution_id),
            lambda: self.ledger.events(replacement.execution_id),
        )
        for read in readers:
            with self.assertRaisesRegex(
                ExecutionClaimError,
                "execution event request hash does not match its immutable operation receipt",
            ):
                read()

    def test_current_projection_rejects_recovery_reason_tampering_after_heartbeat(self):
        old = self.claim(
            operation_id="recovery-reason-after-heartbeat-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id,
            operation_id="recovery-reason-after-heartbeat-operation",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30,
            reason="Lease expired; resume safely.",
        )
        self.ledger.heartbeat(
            replacement.execution_id,
            operation_id="recovery-reason-after-heartbeat-touch",
            now_utc="2026-12-27T02:00:10Z",
            lease_seconds=30,
        )

        # A later HEARTBEAT becomes the projection tail. Corrupt only the
        # earlier RECOVERED event, bypassing the append-only trigger.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            row = connection.execute(
                "SELECT payload_json FROM execution_events "
                "WHERE execution_id=? AND event_type='RECOVERED'",
                (replacement.execution_id,),
            ).fetchone()
            payload = json.loads(row[0])
            payload["reason"] = "Forged recovery rationale."
            connection.execute(
                "UPDATE execution_events SET payload_json=? "
                "WHERE execution_id=? AND event_type='RECOVERED'",
                (
                    json.dumps(
                        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ),
                    replacement.execution_id,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution recovery event pair is inconsistent"
        ):
            self.ledger.get(replacement.execution_id)

    def test_expired_recovered_projection_rejects_origin_tampering_after_heartbeat(self):
        old = self.claim(
            operation_id="recovery-origin-chain-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id,
            operation_id="recovery-origin-chain-first-recovery",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30,
            reason="First recovery.",
        )
        self.ledger.heartbeat(
            replacement.execution_id,
            operation_id="recovery-origin-chain-heartbeat",
            now_utc="2026-12-27T02:00:10Z",
            lease_seconds=5,
        )
        self.ledger.recover(
            replacement.execution_id,
            operation_id="recovery-origin-chain-second-recovery",
            owner_role="recovery",
            now_utc="2026-12-27T02:00:16Z",
            lease_seconds=30,
            reason="Second recovery.",
        )

        # The latest EXPIRED_FOR_RECOVERY event follows a HEARTBEAT, so checking
        # only its immediate predecessor would miss corruption of the first
        # RECOVERED event unless the original recovery pair is also validated.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            row = connection.execute(
                "SELECT payload_json FROM execution_events "
                "WHERE execution_id=? AND event_type='RECOVERED' ORDER BY sequence LIMIT 1",
                (replacement.execution_id,),
            ).fetchone()
            payload = json.loads(row[0])
            payload["reason"] = "Forged first recovery rationale."
            connection.execute(
                "UPDATE execution_events SET payload_json=? "
                "WHERE execution_id=? AND event_type='RECOVERED'",
                (
                    json.dumps(
                        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ),
                    replacement.execution_id,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution recovery event pair is inconsistent"
        ):
            self.ledger.get(replacement.execution_id)

    def test_event_reader_rejects_recovered_project_identity_substitution(self):
        old = self.claim(
            operation_id="recovery-project-identity-claim", lease_seconds=5,
        )
        replacement = self.ledger.recover(
            old.execution_id, operation_id="recovery-project-identity-operation",
            owner_role="recovery", now_utc="2026-12-27T02:00:05Z",
            lease_seconds=30, reason="Lease expired; resume safely.",
        )
        project_b = next(
            project["project_id"]
            for project in REGISTRY["projects"]
            if project["project_id"] != PROJECT_ID
        )

        # Simulate a coordinated bypass of immutable-receipt protection and
        # projection consistency: both now agree on the wrong project, while
        # the predecessor's original receipt remains intact.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_operations_no_update")
            row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id=?",
                ("recovery-project-identity-operation",),
            ).fetchone()
            receipt = json.loads(row[0])
            receipt["project_id"] = project_b
            connection.execute(
                "UPDATE execution_operations SET result_json=? WHERE operation_id=?",
                (
                    json.dumps(
                        receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    ),
                    "recovery-project-identity-operation",
                ),
            )
            connection.execute(
                "UPDATE executions SET project_id=? WHERE execution_id=?",
                (project_b, replacement.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        # The replacement's own receipt is internally consistent, but its
        # predecessor-bound recovery evidence detects the cross-attempt identity
        # substitution on both current-projection and history read paths.
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "recovery receipt project identity does not match predecessor",
        ):
            self.ledger.get(replacement.execution_id)
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "recovery receipt project identity does not match predecessor",
        ):
            self.ledger.get(old.execution_id)
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "recovery receipt project identity does not match predecessor",
        ):
            self.ledger.events(old.execution_id)
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "recovery receipt project identity does not match predecessor",
        ):
            self.ledger.events(replacement.execution_id)

    def test_event_reader_rejects_deleted_event_with_orphaned_receipt(self):
        execution = self.claim(operation_id="orphan-check-claim")
        self.ledger.heartbeat(
            execution.execution_id, operation_id="orphan-check-heartbeat-1",
            now_utc="2026-12-27T02:00:02Z",
        )
        self.ledger.heartbeat(
            execution.execution_id, operation_id="orphan-check-heartbeat-2",
            now_utc="2026-12-27T02:00:04Z",
        )

        # Delete an intermediate event while retaining its immutable receipt.
        # The latest event and current projection remain mutually consistent.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_delete")
            connection.execute(
                "DELETE FROM execution_events WHERE operation_id=?",
                ("orphan-check-heartbeat-1",),
            )
            connection.commit()
        finally:
            connection.close()

        self.assertEqual(self.ledger.get(execution.execution_id).status, "ACTIVE")
        with self.assertRaisesRegex(
            ExecutionClaimError,
            "operation receipt has no matching event",
        ):
            self.ledger.events(execution.execution_id)

    def test_event_reader_does_not_match_orphan_receipt_to_other_execution(self):
        first = self.claim(operation_id="cross-execution-first-claim")
        self.ledger.heartbeat(
            first.execution_id, operation_id="cross-execution-heartbeat-1",
            now_utc="2026-12-27T02:00:02Z",
        )
        self.ledger.heartbeat(
            first.execution_id, operation_id="cross-execution-heartbeat-2",
            now_utc="2026-12-27T02:00:04Z",
        )
        self.ledger.finish(
            first.execution_id, operation_id="cross-execution-finish",
            status="COMPLETED", now_utc="2026-12-27T02:00:06Z",
            evidence_refs=["tests/execution-history.txt"],
        )
        second = self.ledger.claim(
            REGISTRY,
            expected_registry_version=self.version,
            project_id=PROJECT_ID,
            operation_id="cross-execution-second-claim",
            owner_role="research",
            now_utc="2026-12-27T02:00:10Z",
            lease_seconds=10,
        )

        # Move the intermediate event to another valid execution after bypassing
        # append-only protection. A matching operation ID elsewhere is not proof
        # that the owning execution still has its event.
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            connection.execute(
                "UPDATE execution_events SET execution_id=? WHERE operation_id=?",
                (second.execution_id, "cross-execution-heartbeat-1"),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError,
            "operation receipt has no matching event",
        ):
            self.ledger.events(first.execution_id)

    def test_event_reader_rejects_corrupted_persisted_payloads(self):
        execution = self.claim()
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            connection.execute(
                "UPDATE execution_events SET payload_json=? WHERE execution_id=?",
                ("[]", execution.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "canonical JSON object"
        ):
            self.ledger.events(execution.execution_id)

    def test_event_reader_rejects_corrupted_event_type(self):
        execution = self.claim(operation_id="event-integrity")
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            connection.execute(
                "UPDATE execution_events SET event_type=? WHERE execution_id=?",
                ("TAMPERED", execution.execution_id),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(ExecutionClaimError, "event type is invalid"):
            self.ledger.events(execution.execution_id)

    def test_event_reader_rejects_non_chronological_persisted_timestamps(self):
        execution = self.claim()
        self.ledger.heartbeat(
            execution.execution_id, operation_id="heartbeat-after-claim",
            now_utc="2026-12-27T02:00:02Z",
        )
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("DROP TRIGGER execution_events_no_update")
            row = connection.execute(
                "SELECT payload_json FROM execution_events WHERE execution_id=? "
                "ORDER BY sequence LIMIT 1",
                (execution.execution_id,),
            ).fetchone()
            payload = json.loads(row[0])
            payload["now_utc"] = "2026-12-27T02:00:03Z"
            connection.execute(
                "UPDATE execution_events SET occurred_at_utc=?, payload_json=? "
                "WHERE execution_id=? AND event_type='CLAIMED'",
                (
                    "2026-12-27T02:00:03Z",
                    json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
                    execution.execution_id,
                ),
            )
            connection.commit()
        finally:
            connection.close()

        with self.assertRaisesRegex(
            ExecutionClaimError, "timestamps are not chronological"
        ):
            self.ledger.events(execution.execution_id)

    def test_concurrent_claim_race_has_exactly_one_winner(self):
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker(operation_id):
            ledger = ExecutionLedger(self.database)
            barrier.wait()
            try:
                record = ledger.claim(
                    REGISTRY, expected_registry_version=self.version, project_id=PROJECT_ID,
                    operation_id=operation_id, owner_role="worker", now_utc=T0,
                )
                outcome = ("success", record.execution_id)
            except ClaimConflictError:
                outcome = ("conflict", None)
            with lock:
                outcomes.append(outcome)

        threads = [
            threading.Thread(target=worker, args=("race-a",)),
            threading.Thread(target=worker, args=("race-b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sorted(item[0] for item in outcomes), ["conflict", "success"])
        self.assertEqual(len({item[1] for item in outcomes if item[0] == "success"}), 1)

    def test_constructor_rejects_hostile_numeric_subclasses_before_numeric_operations(self):
        with self.assertRaisesRegex(ValueError, "timeout_seconds must be a finite positive number"):
            ExecutionLedger(
                self.database.parent / "hostile-timeout.sqlite3",
                timeout_seconds=HostileFloat(30.0),
            )
        with self.assertRaisesRegex(ValueError, "max_active_tasks must be a positive integer"):
            ExecutionLedger(
                self.database.parent / "hostile-limit.sqlite3",
                max_active_tasks=HostileInt(1),
            )

    def test_lease_validation_rejects_hostile_integer_subclass_before_comparison(self):
        with self.assertRaisesRegex(ValueError, "lease_seconds must be an integer"):
            self.claim(operation_id="hostile-lease", lease_seconds=HostileInt(10))

    def test_invalid_lease_values_are_rejected(self):
        for value in (True, 0, -1, 86401, 1.5):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self.claim(operation_id=f"bad-{value}", lease_seconds=value)


    def test_now_utc_rejects_noncanonical_iso_timestamps(self):
        for index, value in enumerate((
            "2026-12-27 02:00:00Z",
            "2026-12-27T02:00Z",
            "2026-12-27T02:00:00.1234567Z",
        )):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "RFC3339 UTC timestamp"):
                    self.ledger.claim(
                        REGISTRY,
                        expected_registry_version=self.version,
                        project_id=PROJECT_ID,
                        operation_id=f"noncanonical-time-{index}",
                        owner_role="research",
                        now_utc=value,
                    )

    def test_now_utc_accepts_canonical_fractional_rfc3339_timestamp(self):
        execution = self.ledger.claim(
            REGISTRY,
            expected_registry_version=self.version,
            project_id=PROJECT_ID,
            operation_id="canonical-fractional-time",
            owner_role="research",
            now_utc="2026-12-27T02:00:00.123456Z",
            lease_seconds=1,
        )
        self.assertEqual(execution.started_at_utc, "2026-12-27T02:00:00.123456Z")

    def test_public_text_boundaries_reject_hostile_string_subclasses_before_methods(self):
        hostile = HostileString("hostile")
        with self.assertRaisesRegex(ValueError, "operation_id must be"):
            self.claim(operation_id=hostile)
        with self.assertRaisesRegex(ValueError, "project_id must be"):
            self.ledger.claim(
                REGISTRY, expected_registry_version=self.version, project_id=hostile,
                operation_id="hostile-project", owner_role="research", now_utc=T0,
            )
        with self.assertRaisesRegex(ValueError, "owner_role must be"):
            self.claim(operation_id="hostile-owner", owner_role=hostile)
        with self.assertRaisesRegex(ValueError, "RFC3339 UTC timestamp"):
            self.ledger.claim(
                REGISTRY, expected_registry_version=self.version, project_id=PROJECT_ID,
                operation_id="hostile-time", owner_role="research", now_utc=hostile,
            )

    def test_transition_text_boundaries_reject_hostile_string_subclasses(self):
        execution = self.claim()
        hostile = HostileString("hostile")
        with self.assertRaisesRegex(ValueError, "progress must be"):
            self.ledger.heartbeat(
                execution.execution_id, operation_id="hostile-progress",
                now_utc="2026-12-27T02:00:01Z", progress=hostile,
            )
        with self.assertRaisesRegex(ValueError, "status must be"):
            self.ledger.finish(
                execution.execution_id, operation_id="hostile-status", status=hostile,
                now_utc="2026-12-27T02:00:02Z", evidence_refs=["tests/report.txt"],
            )
        with self.assertRaisesRegex(ValueError, "reason must be"):
            self.ledger.finish(
                execution.execution_id, operation_id="hostile-reason", status="FAILED",
                now_utc="2026-12-27T02:00:02Z", reason=hostile,
            )
        with self.assertRaisesRegex(ValueError, "execution_id must be"):
            self.ledger.get(hostile)
        with self.assertRaisesRegex(ValueError, "evidence_refs must contain"):
            self.ledger.finish(
                execution.execution_id, operation_id="hostile-evidence-list",
                status="COMPLETED", now_utc="2026-12-27T02:00:02Z",
                evidence_refs=HostileList(["tests/report.txt"]),
            )


    def test_initialize_rejects_case_variant_noncanonical_metadata_before_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            with closing(sqlite3.connect(database)) as connection:
                connection.execute(
                    "CREATE TABLE EXECUTION_META ("
                    "singleton INTEGER, schema_version INTEGER NOT NULL)"
                )
                connection.execute(
                    "INSERT INTO EXECUTION_META(singleton, schema_version) VALUES (1, 1)"
                )
                connection.commit()
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )

            with self.assertRaisesRegex(
                ExecutionClaimError, "metadata schema is incomplete or invalid"
            ):
                ExecutionLedger(database)

            # Rejected preflight must not mutate the shared DB journal mode.
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name = 'execution_meta' COLLATE NOCASE"
                    ).fetchone()[0],
                    "EXECUTION_META",
                )

    def test_initialize_serializes_competing_schema_writer_before_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("PRAGMA journal_mode = DELETE")

            original = ExecutionLedger._preflight_protection_triggers
            attempted = False

            def verify_exclusion(connection):
                nonlocal attempted
                original(connection)
                if not attempted:
                    attempted = True
                    with closing(sqlite3.connect(database, timeout=0.01)) as adversary:
                        with self.assertRaises(sqlite3.OperationalError):
                            adversary.execute(
                                "CREATE TRIGGER raced_unexpected_execution_trigger "
                                "AFTER INSERT ON execution_events BEGIN SELECT 1; END"
                            )

            with patch.object(
                ExecutionLedger,
                "_preflight_protection_triggers",
                side_effect=verify_exclusion,
            ):
                ExecutionLedger(database)

            self.assertTrue(attempted)
            with closing(sqlite3.connect(database)) as connection:
                self.assertIsNone(
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                        "AND name='raced_unexpected_execution_trigger'"
                    ).fetchone()
                )
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "wal",
                )

    def test_initialize_rejects_malformed_ledger_tables_before_wal(self):
        for table_name in (
            "executions",
            "execution_config",
            "execution_events",
            "execution_operations",
        ):
            with self.subTest(table=table_name), tempfile.TemporaryDirectory() as tmp:
                database = Path(tmp) / "execution.sqlite3"
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute(
                        f"CREATE TABLE {table_name} (unexpected TEXT)"
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )

                with self.assertRaisesRegex(
                    ExecutionClaimError,
                    f"execution-ledger table is invalid: {table_name}",
                ):
                    ExecutionLedger(database)

                # A malformed pre-existing table must be rejected before the
                # shared registry/ledger database is switched to WAL.
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                    stored = connection.execute(
                        "SELECT type, sql FROM sqlite_master WHERE name = ? COLLATE NOCASE",
                        (table_name,),
                    ).fetchone()
                    self.assertEqual(stored[0], "table")
                    self.assertEqual(
                        " ".join(stored[1].split()).casefold(),
                        f"create table {table_name} (unexpected text)",
                    )

    def test_initialize_rejects_case_variant_core_views_before_wal(self):
        # SQLite object names are case-insensitive. A view with the name of an
        # owned ledger table must not be mistaken for an absent table during
        # preflight, and rejection must precede the shared WAL-mode change.
        for table_name in (
            "executions",
            "execution_config",
            "execution_events",
            "execution_operations",
        ):
            view_name = table_name.upper()
            with self.subTest(view=view_name), tempfile.TemporaryDirectory() as tmp:
                database = Path(tmp) / "execution.sqlite3"
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute(
                        f"CREATE VIEW {view_name} AS SELECT 1 AS unexpected"
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )

                with self.assertRaisesRegex(
                    ExecutionClaimError,
                    f"execution-ledger table is invalid: {table_name}",
                ):
                    ExecutionLedger(database)

                # Wrong-type, case-variant objects must remain intact after
                # fail-closed preflight; initialization must not enter WAL.
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                    stored = connection.execute(
                        "SELECT type, sql FROM sqlite_master "
                        "WHERE name = ? COLLATE NOCASE",
                        (table_name,),
                    ).fetchone()
                    self.assertEqual(stored[0], "view")
                    self.assertEqual(
                        " ".join(stored[1].split()).casefold(),
                        f"create view {view_name.casefold()} as select 1 as unexpected",
                    )

    def test_initialize_rejects_replaced_protection_triggers_before_wal(self):
        trigger_cases = (
            ("execution_events_no_update", "execution_events", "UPDATE"),
            ("execution_events_no_delete", "execution_events", "DELETE"),
            ("execution_operations_no_update", "execution_operations", "UPDATE"),
            ("execution_operations_no_delete", "execution_operations", "DELETE"),
        )
        for trigger_name, table_name, operation in trigger_cases:
            with self.subTest(trigger=trigger_name), tempfile.TemporaryDirectory() as tmp:
                database = Path(tmp) / "execution.sqlite3"
                ExecutionLedger(database)
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute("PRAGMA journal_mode = DELETE")
                    connection.execute(f"DROP TRIGGER {trigger_name}")
                    connection.execute(
                        f"CREATE TRIGGER {trigger_name} BEFORE {operation} ON {table_name} "
                        "BEGIN SELECT 1; END"
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )

                with self.assertRaisesRegex(
                    ExecutionClaimError,
                    f"protection trigger is invalid: {trigger_name}",
                ):
                    ExecutionLedger(database)

                # Rejected preflight must not switch the shared DB to WAL.
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                    stored_sql = connection.execute(
                        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?",
                        (trigger_name,),
                    ).fetchone()[0]
                    self.assertTrue(stored_sql.endswith("BEGIN SELECT 1; END"))

    def test_initialize_rejects_replaced_active_execution_index_before_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("PRAGMA journal_mode = DELETE")
                connection.execute("DROP INDEX one_active_execution_per_project")
                connection.execute(
                    "CREATE INDEX one_active_execution_per_project "
                    "ON executions(project_id)"
                )
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )

            with self.assertRaisesRegex(
                ExecutionClaimError,
                "protection index is invalid: one_active_execution_per_project",
            ):
                ExecutionLedger(database)

            # A rejected preflight must preserve both the journal mode and
            # the malformed same-name index rather than silently accepting it.
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )
                index_sql = connection.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='index' AND name=? COLLATE NOCASE",
                    ("one_active_execution_per_project",),
                ).fetchone()[0]
                self.assertEqual(
                    " ".join(index_sql.split()).casefold(),
                    "create index one_active_execution_per_project on executions(project_id)",
                )

    def test_initialize_rejects_replaced_event_lookup_indexes_before_wal(self):
        index_names = (
            "execution_events_by_execution_sequence",
            "execution_events_by_execution_type_sequence",
            "execution_events_by_execution_operation_type",
        )
        for index_name in index_names:
            with self.subTest(index=index_name), tempfile.TemporaryDirectory() as tmp:
                database = Path(tmp) / "execution.sqlite3"
                ExecutionLedger(database)
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute("PRAGMA journal_mode = DELETE")
                    connection.execute(f"DROP INDEX {index_name}")
                    connection.execute(
                        f"CREATE INDEX {index_name} ON execution_events(sequence)"
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )

                with self.assertRaisesRegex(
                    ExecutionClaimError,
                    f"lookup index is invalid: {index_name}",
                ):
                    ExecutionLedger(database)

                # Rejection must preserve the shared DB journal mode and the
                # malformed same-name index; bootstrap must not silently repair it.
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                    stored_sql = connection.execute(
                        "SELECT sql FROM sqlite_master "
                        "WHERE type='index' AND name=? COLLATE NOCASE",
                        (index_name,),
                    ).fetchone()[0]
                    self.assertEqual(
                        " ".join(stored_sql.split()).casefold(),
                        f"create index {index_name} on execution_events(sequence)",
                    )


    def test_initialize_rejects_unexpected_triggers_on_owned_tables_before_wal(self):
        for table_name in (
            "execution_meta",
            "executions",
            "execution_config",
            "execution_events",
            "execution_operations",
        ):
            with self.subTest(table=table_name), tempfile.TemporaryDirectory() as tmp:
                database = Path(tmp) / "execution.sqlite3"
                ExecutionLedger(database)
                trigger_name = f"unexpected_guard_{table_name}"
                with closing(sqlite3.connect(database)) as connection, connection:
                    connection.execute("PRAGMA journal_mode = DELETE")
                    connection.execute(
                        f"CREATE TRIGGER {trigger_name} AFTER INSERT ON {table_name} "
                        "BEGIN SELECT 1; END"
                    )
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )

                with self.assertRaisesRegex(
                    ExecutionClaimError,
                    f"unexpected execution-ledger trigger: {trigger_name}",
                ):
                    ExecutionLedger(database)

                # Reject the unknown trigger before WAL conversion and preserve
                # the exact unexpected object for diagnosis rather than repairing it.
                with closing(sqlite3.connect(database)) as connection:
                    self.assertEqual(
                        connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
                    stored = connection.execute(
                        "SELECT tbl_name, sql FROM sqlite_master "
                        "WHERE type='trigger' AND name=? COLLATE NOCASE",
                        (trigger_name,),
                    ).fetchone()
                    self.assertEqual(stored[0], table_name)
                    self.assertTrue(stored[1].endswith("BEGIN SELECT 1; END"))


    def test_initialize_rejects_existing_foreign_key_violations_before_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("PRAGMA journal_mode = DELETE")
                connection.execute("PRAGMA foreign_keys = OFF")
                connection.execute(
                    "INSERT INTO execution_events("
                    "execution_id, operation_id, event_type, occurred_at_utc, payload_json"
                    ") VALUES (?, ?, ?, ?, ?)",
                    (
                        "missing-execution",
                        "orphan-operation",
                        "CLAIMED",
                        T0,
                        "{}",
                    ),
                )
                violation = connection.execute(
                    "PRAGMA foreign_key_check"
                ).fetchone()
                self.assertIsNotNone(violation)
                self.assertEqual(violation[0], "execution_events")
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )

            with self.assertRaisesRegex(
                ExecutionClaimError, "SQLite foreign-key check failed"
            ):
                ExecutionLedger(database)

            # A pre-existing orphan must be rejected without switching the
            # shared registry/ledger database to WAL or altering the evidence.
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )
                self.assertEqual(
                    connection.execute(
                        "SELECT execution_id FROM execution_events "
                        "WHERE operation_id = ?",
                        ("orphan-operation",),
                    ).fetchone()[0],
                    "missing-execution",
                )



    def test_recovery_origin_validation_does_not_replay_entire_recovery_chain(self):
        execution = self.claim(
            operation_id="bounded-recovery-claim", lease_seconds=1
        )
        for index in range(8):
            second = index + 1
            execution = self.ledger.recover(
                execution.execution_id,
                operation_id=f"bounded-recovery-{index}",
                owner_role="research",
                now_utc=f"2026-12-27T02:00:{second:02d}Z",
                lease_seconds=1,
                reason="bounded-origin-validation-regression",
            )

        original = ExecutionLedger._validate_event_receipt_binding
        depth = 0
        maximum_depth = 0

        def track_validation(*args, **kwargs):
            nonlocal depth, maximum_depth
            depth += 1
            maximum_depth = max(maximum_depth, depth)
            try:
                return original(*args, **kwargs)
            finally:
                depth -= 1

        with patch.object(
            ExecutionLedger,
            "_validate_event_receipt_binding",
            staticmethod(track_validation),
        ):
            current = self.ledger.get(execution.execution_id)

        self.assertEqual(current.status, "ACTIVE")
        self.assertEqual(current.recovered_from_execution_id, execution.recovered_from_execution_id)
        self.assertLessEqual(
            maximum_depth,
            2,
            "current-record validation must not recursively replay the recovery chain",
        )

    def test_execution_origin_index_rejects_a_second_origin_event(self):
        execution = self.claim(operation_id="single-origin-claim")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO execution_events("
                    "execution_id, operation_id, event_type, occurred_at_utc, payload_json"
                    ") VALUES (?, ?, 'RECOVERED', ?, ?)",
                    (
                        execution.execution_id,
                        "second-origin-event",
                        "2026-12-27T02:00:01Z",
                        "{}",
                    ),
                )

    def test_initialize_rejects_duplicate_origin_events_before_wal(self):
        execution = self.claim(operation_id="duplicate-origin-claim")
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute("DROP INDEX one_execution_origin_event")
            connection.execute(
                "INSERT INTO execution_events("
                "execution_id, operation_id, event_type, occurred_at_utc, payload_json"
                ") VALUES (?, ?, 'RECOVERED', ?, ?)",
                (
                    execution.execution_id,
                    "forged-second-origin",
                    "2026-12-27T02:00:01Z",
                    "{}",
                ),
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "delete",
            )

        with self.assertRaisesRegex(
            ExecutionClaimError, "contains multiple origin events"
        ):
            ExecutionLedger(self.database)

        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "delete",
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM execution_events "
                    "WHERE execution_id=? AND event_type IN ('CLAIMED','RECOVERED')",
                    (execution.execution_id,),
                ).fetchone()[0],
                2,
            )

    def test_initialize_rejects_replaced_execution_origin_index_before_wal(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("PRAGMA journal_mode = DELETE")
                connection.execute("DROP INDEX one_execution_origin_event")
                connection.execute(
                    "CREATE INDEX one_execution_origin_event "
                    "ON execution_events(execution_id)"
                )

            with self.assertRaisesRegex(
                ExecutionClaimError,
                "protection index is invalid: one_execution_origin_event",
            ):
                ExecutionLedger(database)

            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "delete",
                )
                stored_sql = connection.execute(
                    "SELECT sql FROM sqlite_master "
                    "WHERE type='index' AND name=? COLLATE NOCASE",
                    ("one_execution_origin_event",),
                ).fetchone()[0]
                self.assertEqual(
                    " ".join(stored_sql.split()).casefold(),
                    "create index one_execution_origin_event "
                    "on execution_events(execution_id)",
                )

    def test_get_rejects_nonchronological_immediate_predecessor_event(self):
        claimed = self.claim(lease_seconds=100)
        self.ledger.heartbeat(
            claimed.execution_id,
            operation_id="heartbeat-1",
            now_utc="2026-12-27T02:00:10Z",
            lease_seconds=20,
        )
        self.ledger.heartbeat(
            claimed.execution_id,
            operation_id="heartbeat-2",
            now_utc="2026-12-27T02:00:20Z",
            lease_seconds=10,
        )

        # Simulate an offline writer bypassing immutable-row triggers and
        # recomputing the public request hash. The predecessor receipt remains
        # internally valid, but its event time is now later than the current
        # heartbeat. Current-projection reads must reject this reversed tail.
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER execution_events_no_update")
            connection.execute("DROP TRIGGER execution_operations_no_update")
            event_row = connection.execute(
                "SELECT payload_json FROM execution_events WHERE operation_id = ?",
                ("heartbeat-1",),
            ).fetchone()
            payload = json.loads(event_row[0])
            payload["now_utc"] = "2026-12-27T02:00:30Z"
            payload_json = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            receipt_row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id = ?",
                ("heartbeat-1",),
            ).fetchone()
            receipt = json.loads(receipt_row[0])
            receipt["last_heartbeat_at_utc"] = "2026-12-27T02:00:30Z"
            receipt["lease_expires_at_utc"] = "2026-12-27T02:00:40Z"
            receipt_json = json.dumps(
                receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            request_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            connection.execute(
                "UPDATE execution_events SET occurred_at_utc = ?, payload_json = ? "
                "WHERE operation_id = ?",
                ("2026-12-27T02:00:30Z", payload_json, "heartbeat-1"),
            )
            connection.execute(
                "UPDATE execution_operations SET request_hash = ?, result_json = ? "
                "WHERE operation_id = ?",
                (request_hash, receipt_json, "heartbeat-1"),
            )
            connection.commit()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution event timestamps are not chronological"
        ):
            self.ledger.get(claimed.execution_id)



    def test_get_rejects_nonchronological_recovery_predecessor_event(self):
        claimed = self.claim(
            operation_id="recovery-chronology-claim", lease_seconds=1
        )
        recovered = self.ledger.recover(
            claimed.execution_id,
            operation_id="recovery-chronology-operation",
            owner_role="research",
            now_utc="2026-12-27T02:00:02Z",
            lease_seconds=10,
            reason="recovery-predecessor-chronology-regression",
        )

        # Simulate an offline writer that bypasses append-only triggers and
        # recomputes the original claim receipt. The predecessor remains
        # internally self-consistent, but now occurs after the recovery pair.
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP TRIGGER execution_events_no_update")
            connection.execute("DROP TRIGGER execution_operations_no_update")
            event_row = connection.execute(
                "SELECT payload_json FROM execution_events WHERE operation_id = ?",
                ("recovery-chronology-claim",),
            ).fetchone()
            payload = json.loads(event_row[0])
            payload["now_utc"] = "2026-12-27T02:00:03Z"
            payload_json = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            receipt_row = connection.execute(
                "SELECT result_json FROM execution_operations WHERE operation_id = ?",
                ("recovery-chronology-claim",),
            ).fetchone()
            receipt = json.loads(receipt_row[0])
            receipt["started_at_utc"] = "2026-12-27T02:00:03Z"
            receipt["last_heartbeat_at_utc"] = "2026-12-27T02:00:03Z"
            receipt["lease_expires_at_utc"] = "2026-12-27T02:00:04Z"
            receipt_json = json.dumps(
                receipt, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            request_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
            connection.execute(
                "UPDATE execution_events SET occurred_at_utc = ?, payload_json = ? "
                "WHERE operation_id = ?",
                ("2026-12-27T02:00:03Z", payload_json, "recovery-chronology-claim"),
            )
            connection.execute(
                "UPDATE execution_operations SET request_hash = ?, result_json = ? "
                "WHERE operation_id = ?",
                (request_hash, receipt_json, "recovery-chronology-claim"),
            )
            connection.commit()

        with self.assertRaisesRegex(
            ExecutionClaimError, "execution event timestamps are not chronological"
        ):
            self.ledger.get(recovered.execution_id)


    def test_initialize_retains_exclusive_writer_reservation_through_wal_switch(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("PRAGMA journal_mode = DELETE")

            original = ExecutionLedger._enable_wal
            writer_blocked = False

            def verify_writer_exclusion(connection):
                nonlocal writer_blocked
                # This hook runs after the preflight transaction committed but
                # immediately before WAL conversion: EXCLUSIVE mode must still
                # exclude a competing schema writer across that boundary.
                with closing(sqlite3.connect(database, timeout=0.01)) as adversary:
                    with self.assertRaises(sqlite3.OperationalError):
                        adversary.execute(
                            "CREATE TRIGGER raced_after_locked_preflight "
                            "AFTER INSERT ON execution_events BEGIN SELECT 1; END"
                        )
                writer_blocked = True
                return original(connection)

            with patch.object(
                ExecutionLedger,
                "_enable_wal",
                side_effect=verify_writer_exclusion,
            ):
                ExecutionLedger(database)

            self.assertTrue(writer_blocked)
            with closing(sqlite3.connect(database)) as connection:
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

    def test_initialize_preserves_delete_mode_when_reader_blocks_exclusive_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as setup, setup:
                setup.execute("PRAGMA journal_mode = DELETE")

            reader = sqlite3.connect(database, isolation_level=None)
            try:
                reader.execute("BEGIN")
                reader.execute(
                    "SELECT execution_id FROM executions LIMIT 1"
                ).fetchone()
                with self.assertRaises(sqlite3.OperationalError):
                    ExecutionLedger(database, timeout_seconds=0.001)
                with closing(sqlite3.connect(database)) as verification:
                    self.assertEqual(
                        verification.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                        "delete",
                    )
            finally:
                reader.rollback()
                reader.close()

            # Once the reader releases its lock, initialization can proceed normally.
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as verification:
                self.assertEqual(
                    verification.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "wal",
                )


    def test_initialize_serializes_competing_writer_during_existing_wal_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "execution.sqlite3"
            ExecutionLedger(database)
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "wal",
                )

            original = ExecutionLedger._preflight_protection_triggers
            attempted = False

            def verify_exclusion(connection):
                nonlocal attempted
                original(connection)
                if not attempted:
                    attempted = True
                    with closing(sqlite3.connect(database, timeout=0.01)) as adversary:
                        with self.assertRaises(sqlite3.OperationalError):
                            adversary.execute(
                                "CREATE TRIGGER raced_wal_execution_trigger "
                                "AFTER INSERT ON execution_events BEGIN SELECT 1; END"
                            )

            with patch.object(
                ExecutionLedger,
                "_preflight_protection_triggers",
                side_effect=verify_exclusion,
            ):
                ExecutionLedger(database)

            self.assertTrue(attempted)
            with closing(sqlite3.connect(database)) as connection:
                self.assertIsNone(
                    connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                        "AND name='raced_wal_execution_trigger'"
                    ).fetchone()
                )
                self.assertEqual(
                    connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                    "wal",
                )

    def test_execution_public_methods_reject_reassigned_instances_before_dispatch(self):
        calls = []

        class HostileLayout:
            def _validate_operation(self, *args, **kwargs):
                calls.append('validate_operation')
            def _lease_seconds(self, *args, **kwargs):
                calls.append('lease_seconds')
            def _transition(self, *args, **kwargs):
                calls.append('transition')
            def _connect(self, *args, **kwargs):
                calls.append('connect')
            def _replay_or_conflict(self, *args, **kwargs):
                calls.append('replay_or_conflict')
            def _validated_current_record(self, *args, **kwargs):
                calls.append('validated_current_record')
            def _validated_event_payload(self, *args, **kwargs):
                calls.append('validated_event_payload')
            def _validate_event_receipt_binding(self, *args, **kwargs):
                calls.append('validate_event_receipt_binding')
            def _validate_recovery_origin(self, *args, **kwargs):
                calls.append('validate_recovery_origin')
            def _append(self, *args, **kwargs):
                calls.append('append')
            def _receipt(self, *args, **kwargs):
                calls.append('receipt')
            def _record_from_receipt(self, *args, **kwargs):
                calls.append('record_from_receipt')

        operations = (
            lambda: ExecutionLedger.claim(
                self.ledger, REGISTRY,
                expected_registry_version=self.version,
                project_id=PROJECT_ID,
                operation_id='class-guard-claim',
                owner_role='research', now_utc=T0, lease_seconds=10,
            ),
            lambda: ExecutionLedger.heartbeat(
                self.ledger, 'missing', operation_id='class-guard-heartbeat', now_utc=T0,
            ),
            lambda: ExecutionLedger.finish(
                self.ledger, 'missing', operation_id='class-guard-finish',
                status='FAILED', now_utc=T0, reason='class-guard-regression',
            ),
            lambda: ExecutionLedger.recover(
                self.ledger, 'missing', operation_id='class-guard-recover',
                owner_role='research', now_utc=T0, lease_seconds=10,
                reason='class-guard-regression',
            ),
            lambda: ExecutionLedger.get(self.ledger, 'missing'),
            lambda: ExecutionLedger.events(self.ledger, 'missing'),
        )

        for index, operation in enumerate(operations):
            with self.subTest(operation=index):
                self.ledger.__class__ = HostileLayout
                try:
                    with self.assertRaisesRegex(
                        TypeError, 'ExecutionLedger does not support subclassing'
                    ):
                        operation()
                finally:
                    self.ledger.__class__ = ExecutionLedger

        self.assertEqual(calls, [])
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM executions').fetchone()[0], 0)
            self.assertEqual(connection.execute('SELECT COUNT(*) FROM execution_events').fetchone()[0], 0)
            self.assertEqual(connection.execute('PRAGMA integrity_check').fetchone()[0], 'ok')


    def test_claim_rejects_runtime_class_reassignment_before_limit_property_dispatch(self):
        calls = []

        class HostileLayout:
            @property
            def max_active_tasks(self):
                calls.append("max_active_tasks")
                return 1

        original_validate = ExecutionLedger._validate_operation

        def reassign_after_entry(operation_id):
            self.ledger.__class__ = HostileLayout
            return original_validate(operation_id)

        with patch.object(
            ExecutionLedger,
            "_validate_operation",
            side_effect=reassign_after_entry,
        ):
            with self.assertRaisesRegex(
                TypeError, "ExecutionLedger does not support subclassing"
            ):
                ExecutionLedger.claim(
                    self.ledger,
                    REGISTRY,
                    expected_registry_version=self.version,
                    project_id=PROJECT_ID,
                    operation_id="class-guard-limit-property",
                    owner_role="research",
                    now_utc=T0,
                    lease_seconds=10,
                )

        self.ledger.__class__ = ExecutionLedger
        self.assertEqual(calls, [])
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM execution_events").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0],
                "ok",
            )



    def test_claim_rejects_runtime_class_reassignment_before_active_limit_check(self):
        calls = []

        class HostileLayout:
            @property
            def max_active_tasks(self):
                calls.append("max_active_tasks")
                return 1

        original_connect = ExecutionLedger._connect

        def reassign_after_connection(ledger):
            connection = original_connect(ledger)
            ledger.__class__ = HostileLayout
            return connection

        try:
            with patch.object(
                ExecutionLedger,
                "_connect",
                side_effect=reassign_after_connection,
            ):
                with self.assertRaisesRegex(
                    TypeError, "ExecutionLedger does not support subclassing"
                ):
                    ExecutionLedger.claim(
                        self.ledger,
                        REGISTRY,
                        expected_registry_version=self.version,
                        project_id=PROJECT_ID,
                        operation_id="class-guard-active-limit-check",
                        owner_role="research",
                        now_utc=T0,
                        lease_seconds=10,
                    )
        finally:
            self.ledger.__class__ = ExecutionLedger

        self.assertEqual(calls, [])
        with closing(self.ledger._connect()) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM executions").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM execution_events").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0],
                "ok",
            )


if __name__ == "__main__":
    unittest.main()
