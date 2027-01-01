import sqlite3
import threading
from unittest import mock
from contextlib import closing
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import paper_factory.ledger as ledger_module
from paper_factory.ledger import AppendOnlyLedger, LedgerIntegrityError


class LedgerTests(unittest.TestCase):
    def test_append_only_ledger_retains_its_class_docstring(self):
        self.assertIn("SQLite event store", AppendOnlyLedger.__doc__)

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Path(self.temp_dir.name) / "ledger.sqlite3"
        self.ledger = AppendOnlyLedger(self.db)

    def tearDown(self):
        self.temp_dir.cleanup()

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
                raise sqlite3.OperationalError("simulated close failure")

        connection = FailingConnection()
        with mock.patch(
            "paper_factory.ledger.sqlite3.connect",
            return_value=connection,
        ):
            with self.assertRaisesRegex(
                sqlite3.OperationalError, "simulated connection setup failure"
            ):
                self.ledger._connect()

        self.assertTrue(connection.closed)
        self.assertEqual(
            connection.statements,
            ["PRAGMA busy_timeout = 30000", "PRAGMA foreign_keys = ON"],
        )

    def test_ledger_subclass_creation_is_rejected_before_weak_key_registry_access(self):
        alternate_path = Path(self.temp_dir.name) / "subclass-ledger.sqlite3"
        existing_hash = hash(self.ledger)

        with self.assertRaisesRegex(TypeError, "does not support subclassing"):
            class EqualLedger(AppendOnlyLedger):
                def __init__(self, database_path):
                    pass

                def __eq__(self, other):
                    return True

                def __hash__(self):
                    return existing_hash

        with self.assertRaisesRegex(TypeError, "does not support subclassing"):
            class UnhashableLedger(AppendOnlyLedger):
                __hash__ = None

        class HashTrap:
            def __hash__(self):
                raise AssertionError("weak-key hashing must not execute")

            def __eq__(self, other):
                raise AssertionError("weak-key equality must not execute")

        for probe in (HashTrap(), []):
            with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                AppendOnlyLedger.database_path.fget(probe)

        self.assertFalse(alternate_path.exists())
        self.assertEqual(self.ledger.database_path, self.db)
        self.assertTrue(self.ledger.verify_integrity())

    def test_identity_registry_survives_post_init_class_reassignment(self):
        alternate_path = Path(self.temp_dir.name) / "identity-peer.sqlite3"
        alternate = AppendOnlyLedger(alternate_path)

        class HostileLayout:
            __slots__ = ("__weakref__",)

            def __hash__(self):
                return hash(alternate)

            def __eq__(self, other):
                return True

        self.ledger.__class__ = HostileLayout
        self.assertEqual(hash(self.ledger), hash(alternate))
        self.assertTrue(self.ledger == alternate)
        with self.assertRaisesRegex(TypeError, "does not support subclassing"):
            AppendOnlyLedger.database_path.fget(self.ledger)
        self.assertEqual(alternate.database_path, alternate_path)
        self.ledger.__class__ = AppendOnlyLedger
        self.assertEqual(self.ledger.database_path, self.db)
        self.assertTrue(self.ledger.verify_integrity())
        self.assertTrue(alternate.verify_integrity())

    def test_public_operations_pin_connection_factory_after_runtime_class_reassignment(self):
        ledger = self.ledger
        hostile_connect_calls = []
        hostile_preflight_calls = []

        class HostileLayout:
            __slots__ = ("__weakref__",)

            @staticmethod
            def _canonical_payload(payload):
                hostile_preflight_calls.append("canonical_payload")
                return AppendOnlyLedger._canonical_payload(payload)

            @staticmethod
            def _timestamp(value):
                hostile_preflight_calls.append("timestamp")
                return AppendOnlyLedger._timestamp(value)

            def _connect(self):
                hostile_connect_calls.append(True)
                raise AssertionError("hostile connection factory must not be dispatched")

        ledger.__class__ = HostileLayout
        try:
            operations = (
                lambda: AppendOnlyLedger.events(ledger),
                lambda: AppendOnlyLedger.verify_integrity(ledger),
                lambda: AppendOnlyLedger.append(
                    ledger,
                    event_id="hostile-dispatch-attempt",
                    account_id="paper-1",
                    event_type="observation",
                    payload={"source": "class-reassignment"},
                    occurred_at=datetime(2027, 1, 2, tzinfo=timezone.utc),
                ),
                lambda: AppendOnlyLedger.verified_event_stream(ledger).__enter__(),
            )
            for operation in operations:
                with self.subTest(operation=operation):
                    with self.assertRaisesRegex(
                        TypeError, "does not support subclassing"
                    ):
                        operation()
        finally:
            ledger.__class__ = AppendOnlyLedger

        self.assertEqual(hostile_connect_calls, [])
        self.assertEqual(hostile_preflight_calls, [])
        self.assertTrue(ledger.verify_integrity())
        self.assertEqual(ledger.events(), [])

    def test_append_pins_helpers_before_connection_identity_validation(self):
        helper_calls = []

        class HostileLayout:
            __slots__ = ("__weakref__",)

            def _canonical_payload(self, payload):
                helper_calls.append("canonical_payload")
                raise AssertionError("hostile canonicalizer must not execute")

            def _timestamp(self, value):
                helper_calls.append("timestamp")
                raise AssertionError("hostile timestamp helper must not execute")

        self.ledger.__class__ = HostileLayout
        try:
            with self.assertRaisesRegex(TypeError, "does not support subclassing"):
                AppendOnlyLedger.append(
                    self.ledger,
                    event_id="hostile-preconnect",
                    account_id="paper-1",
                    event_type="observation",
                    payload={"value": "safe"},
                )
        finally:
            self.ledger.__class__ = AppendOnlyLedger

        self.assertEqual(helper_calls, [])
        self.assertEqual(self.ledger.events(), [])
        self.assertTrue(self.ledger.verify_integrity())

    def test_public_operations_pin_helpers_after_sqlite_connect_class_reassignment(self):
        helper_calls = []

        class HostileLayout:
            __slots__ = ("__weakref__",)

            def _canonical_payload(self, payload):
                helper_calls.append("canonical_payload")
                raise AssertionError("hostile canonicalizer must not execute")

            def _timestamp(self, value):
                helper_calls.append("timestamp")
                raise AssertionError("hostile timestamp helper must not execute")

            def _verify_integrity_connection(self, connection):
                helper_calls.append("verify_integrity_connection")
                raise AssertionError("hostile integrity verifier must not execute")

            def _hash_event(self, *args):
                helper_calls.append("hash_event")
                raise AssertionError("hostile event hasher must not execute")

            def _to_event(self, row):
                helper_calls.append("to_event")
                raise AssertionError("hostile event decoder must not execute")

        original_connect = ledger_module.sqlite3.connect

        def run_with_class_reassignment(operation):
            def connect_then_reassign(*args, **kwargs):
                connection = original_connect(*args, **kwargs)
                self.ledger.__class__ = HostileLayout
                return connection

            with mock.patch(
                "paper_factory.ledger.sqlite3.connect",
                side_effect=connect_then_reassign,
            ):
                try:
                    return operation()
                finally:
                    self.ledger.__class__ = AppendOnlyLedger

        first = run_with_class_reassignment(
            lambda: AppendOnlyLedger.append(
                self.ledger,
                event_id="connect-seam-event",
                account_id="paper-1",
                event_type="observation",
                payload={"value": "persisted"},
            )
        )
        replay = run_with_class_reassignment(
            lambda: AppendOnlyLedger.append(
                self.ledger,
                event_id="connect-seam-event",
                account_id="paper-1",
                event_type="observation",
                payload={"value": "persisted"},
            )
        )
        listed = run_with_class_reassignment(
            lambda: AppendOnlyLedger.events(self.ledger)
        )
        verified = run_with_class_reassignment(
            lambda: AppendOnlyLedger.verify_integrity(self.ledger)
        )

        def stream_first_event():
            with AppendOnlyLedger.verified_event_stream(self.ledger) as (stream, _, _):
                return next(stream)

        streamed = run_with_class_reassignment(stream_first_event)

        self.assertEqual(helper_calls, [])
        self.assertEqual(first.event_id, "connect-seam-event")
        self.assertEqual(replay, first)
        self.assertEqual(listed, [first])
        self.assertTrue(verified)
        self.assertEqual(streamed, first)
        self.assertTrue(self.ledger.verify_integrity())


    def test_database_path_uses_identity_registry_across_class_reassignment_race(self):
        alternate_path = Path(self.temp_dir.name) / "identity-race-peer.sqlite3"
        alternate = AppendOnlyLedger(alternate_path)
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
            __slots__ = ("__weakref__",)

            def __hash__(self):
                return hash(alternate)

            def __eq__(self, other):
                return True

        def read_path():
            try:
                outcomes.append(self.ledger.database_path)
            except BaseException as exc:
                outcomes.append(exc)

        pausing_lock = PausingLock()
        with mock.patch.object(
            ledger_module, "_LEDGER_IDENTITY_LOCK", pausing_lock
        ):
            worker = threading.Thread(target=read_path)
            worker.start()
            try:
                # The getter has passed its exact-type check and is now waiting
                # immediately before the registry lookup.
                self.assertTrue(entered.wait(timeout=2))
                self.ledger.__class__ = HostileLayout
                self.assertEqual(hash(self.ledger), hash(alternate))
                self.assertTrue(self.ledger == alternate)
            finally:
                release.set()
                worker.join(timeout=2)
                self.ledger.__class__ = AppendOnlyLedger

        self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], TypeError)
        self.assertIn("does not support subclassing", str(outcomes[0]))
        self.assertEqual(self.ledger.database_path, self.db)
        self.assertEqual(alternate.database_path, alternate_path)
        self.assertTrue(self.ledger.verify_integrity())
        self.assertTrue(alternate.verify_integrity())

    def test_constructor_rechecks_exact_class_after_identity_lock_wait(self):
        ledger = AppendOnlyLedger.__new__(AppendOnlyLedger)
        database = Path(self.temp_dir.name) / "constructor-race.sqlite3"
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
            __slots__ = ("__weakref__",)

            def _initialize(self):
                hostile_initializers.append(True)

        def initialize():
            try:
                ledger.__init__(database)
                outcomes.append("initialized")
            except BaseException as exc:
                outcomes.append(exc)

        with mock.patch.object(
            ledger_module, "_LEDGER_IDENTITY_LOCK", PausingLock()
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
        ledger.__class__ = AppendOnlyLedger
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], TypeError)
        self.assertIn("does not support subclassing", str(outcomes[0]))
        self.assertEqual(hostile_initializers, [])
        self.assertFalse(database.exists())
        with self.assertRaisesRegex(LedgerIntegrityError, "identity is not initialized"):
            _ = ledger.database_path

        # A rejected race must not poison the one-time initialization reservation.
        ledger.__init__(database)
        self.assertEqual(ledger.database_path, database)
        self.assertTrue(ledger.verify_integrity())

    def test_constructor_uses_base_bootstrap_after_post_reservation_class_reassignment(self):
        ledger = AppendOnlyLedger.__new__(AppendOnlyLedger)
        database = Path(self.temp_dir.name) / "bootstrap-race.sqlite3"
        entered = threading.Event()
        release = threading.Event()
        outcomes = []
        hostile_initializers = []
        original_mkdir = ledger_module.Path.mkdir

        def pausing_mkdir(path, *args, **kwargs):
            if path == database.parent:
                entered.set()
                if not release.wait(timeout=2):
                    raise AssertionError("constructor bootstrap was not released")
            return original_mkdir(path, *args, **kwargs)

        class HostileLayout:
            __slots__ = ("__weakref__",)

            def _initialize(self):
                hostile_initializers.append(True)

        def initialize():
            try:
                ledger.__init__(database)
                outcomes.append("initialized")
            except BaseException as exc:
                outcomes.append(exc)

        with mock.patch.object(ledger_module.Path, "mkdir", new=pausing_mkdir):
            worker = threading.Thread(target=initialize)
            worker.start()
            try:
                self.assertTrue(entered.wait(timeout=2))
                ledger.__class__ = HostileLayout
            finally:
                release.set()
                worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        ledger.__class__ = AppendOnlyLedger
        self.assertEqual(len(outcomes), 1)
        self.assertIsInstance(outcomes[0], TypeError)
        self.assertIn("does not support subclassing", str(outcomes[0]))
        self.assertEqual(hostile_initializers, [])
        self.assertFalse(database.exists())
        with self.assertRaisesRegex(LedgerIntegrityError, "identity is not initialized"):
            _ = ledger.database_path

        ledger.__init__(database)
        self.assertEqual(ledger.database_path, database)
        self.assertTrue(ledger.verify_integrity())

    def test_database_path_is_immutable_after_ledger_initialization(self):
        self.ledger.append(
            event_id="immutable-path-original",
            account_id="paper-1",
            event_type="observation",
            payload={"source": "original-ledger"},
        )
        alternate_path = Path(self.temp_dir.name) / "alternate.sqlite3"
        alternate = AppendOnlyLedger(alternate_path)
        alternate.append(
            event_id="immutable-path-alternate",
            account_id="paper-1",
            event_type="observation",
            payload={"source": "alternate-ledger"},
        )

        self.assertEqual(self.ledger.database_path, self.db)
        operations = (
            ("setattr", setattr),
            ("object.__setattr__", object.__setattr__),
            ("delattr", delattr),
            ("object.__delattr__", object.__delattr__),
        )
        for operation, mutate in operations:
            for attribute in ("database_path", "_database_path"):
                with self.subTest(operation=operation, attribute=attribute):
                    with self.assertRaises(AttributeError):
                        if operation in ("delattr", "object.__delattr__"):
                            mutate(self.ledger, attribute)
                        else:
                            mutate(self.ledger, attribute, alternate_path)

        with self.assertRaisesRegex(LedgerIntegrityError, "storage identity is already initialized"):
            self.ledger.__init__(alternate_path)

        self.assertEqual(self.ledger.database_path, self.db)
        self.assertEqual([event.event_id for event in self.ledger.events()], ["immutable-path-original"])
        self.assertEqual([event.event_id for event in alternate.events()], ["immutable-path-alternate"])
        self.assertTrue(self.ledger.verify_integrity())
        self.assertTrue(alternate.verify_integrity())

    def test_database_path_rejects_reentrant_pathlike_without_invoking_callback(self):
        ledger = AppendOnlyLedger.__new__(AppendOnlyLedger)
        original_path = Path(self.temp_dir.name) / "reentrant-original.sqlite3"
        alternate_path = Path(self.temp_dir.name) / "reentrant" / "alternate.sqlite3"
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
        with self.assertRaisesRegex(LedgerIntegrityError, "identity is not initialized"):
            _ = ledger.database_path

        # A rejected custom path must not poison the one-time initialization.
        ledger.__init__(original_path)
        self.assertEqual(ledger.database_path, original_path)
        self.assertTrue(ledger.verify_integrity())

    def test_database_path_allows_only_one_concurrent_initialization(self):
        ledger = AppendOnlyLedger.__new__(AppendOnlyLedger)
        barrier = threading.Barrier(2)
        paths = (
            Path(self.temp_dir.name) / "concurrent-a.sqlite3",
            Path(self.temp_dir.name) / "concurrent-b.sqlite3",
        )

        def initialize(path):
            barrier.wait()
            try:
                ledger.__init__(path)
                return "initialized"
            except LedgerIntegrityError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(initialize, paths))

        self.assertCountEqual(outcomes, ["initialized", "rejected"])
        self.assertIn(ledger.database_path, paths)
        self.assertTrue(ledger.verify_integrity())

    def test_verify_integrity_checks_schema_inside_one_read_transaction(self):
        transaction_states = []
        original_preflight = AppendOnlyLedger._preflight_existing_schema

        def inspect_transaction(connection):
            transaction_states.append(connection.in_transaction)
            return original_preflight(connection)

        with mock.patch.object(
            AppendOnlyLedger,
            "_preflight_existing_schema",
            side_effect=inspect_transaction,
        ):
            self.assertTrue(self.ledger.verify_integrity())

        self.assertEqual(transaction_states, [True])

    def test_integrity_streams_history_without_fetchall(self):
        for index in range(3):
            self.ledger.append(
                event_id=f"evt-stream-{index}",
                account_id="paper-1",
                event_type="observation",
                payload={"index": str(index)},
            )

        original_connect = self.ledger._connect
        scanned_sequences = []

        class StreamingCursor:
            def __init__(self, cursor):
                self.cursor = cursor

            def __iter__(self):
                return self

            def __next__(self):
                row = next(self.cursor)
                scanned_sequences.append(row["sequence"])
                return row

            def fetchall(self):
                raise AssertionError("integrity scan must not materialize all ledger rows")

            def __getattr__(self, name):
                return getattr(self.cursor, name)

        class StreamingConnection:
            def __init__(self, connection):
                self.connection = connection

            def execute(self, sql, parameters=()):
                cursor = self.connection.execute(sql, parameters)
                normalized = " ".join(sql.split()).upper()
                if normalized == "SELECT * FROM LEDGER_EVENTS ORDER BY SEQUENCE":
                    return StreamingCursor(cursor)
                return cursor

            def __getattr__(self, name):
                return getattr(self.connection, name)

        with mock.patch.object(
            AppendOnlyLedger,
            "_connect",
            new=lambda ledger: StreamingConnection(original_connect()),
        ):
            self.assertTrue(self.ledger.verify_integrity())

        self.assertEqual(scanned_sequences, [1, 2, 3])

    def test_initialize_serializes_competing_schema_writer_during_wal_preflight(self):
        original = AppendOnlyLedger._preflight_existing_schema
        attempted = False

        def verify_writer_exclusion(connection):
            nonlocal attempted
            original(connection)
            if not attempted:
                attempted = True
                with closing(sqlite3.connect(self.db, timeout=0.01)) as adversary:
                    with self.assertRaises(sqlite3.OperationalError):
                        adversary.execute(
                            "CREATE TRIGGER raced_during_preflight "
                            "AFTER INSERT ON ledger_events BEGIN SELECT 1; END"
                        )

        with mock.patch.object(
            AppendOnlyLedger,
            "_preflight_existing_schema",
            side_effect=verify_writer_exclusion,
        ):
            AppendOnlyLedger(self.db)

        self.assertTrue(attempted)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='trigger' "
                    "AND name='raced_during_preflight'"
                ).fetchone()
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(),
                "wal",
            )

    def test_initialize_retains_exclusive_writer_lock_through_wal_switch(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("PRAGMA journal_mode = DELETE")

        original = AppendOnlyLedger._enable_wal
        writer_blocked = False

        def verify_writer_exclusion(connection):
            nonlocal writer_blocked
            # This hook runs after the rollback-journal preflight commit and
            # immediately before WAL conversion. The exclusive file lock must
            # still prevent a schema writer from slipping into that gap.
            with closing(sqlite3.connect(self.db, timeout=0.01)) as adversary:
                with self.assertRaises(sqlite3.OperationalError):
                    adversary.execute(
                        "CREATE TRIGGER raced_after_locked_preflight "
                        "AFTER INSERT ON ledger_events BEGIN SELECT 1; END"
                    )
            writer_blocked = True
            return original(connection)

        with mock.patch.object(
            AppendOnlyLedger,
            "_enable_wal",
            side_effect=verify_writer_exclusion,
        ):
            AppendOnlyLedger(self.db)

        self.assertTrue(writer_blocked)
        with closing(sqlite3.connect(self.db)) as connection:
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

    def test_incompatible_existing_schema_is_rejected_before_wal_mutation(self):
        malformed_db = Path(self.temp_dir.name) / "malformed-ledger.sqlite3"
        with closing(sqlite3.connect(malformed_db)) as connection, connection:
            connection.execute(
                """
                CREATE TABLE ledger_events (
                    sequence INTEGER PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                )
                """
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

        with self.assertRaisesRegex(
            LedgerIntegrityError, "uniqueness constraints are incomplete"
        ):
            AppendOnlyLedger(malformed_db)

        with closing(sqlite3.connect(malformed_db)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            self.assertEqual(
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchall(),
                [("ledger_events",)],
            )
            self.assertEqual(
                connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'trigger'"
                ).fetchall(),
                [],
            )
        self.assertFalse(Path(f"{malformed_db}-wal").exists())
        self.assertFalse(Path(f"{malformed_db}-shm").exists())

    def test_non_table_ledger_object_is_rejected_before_wal_mutation(self):
        malformed_db = Path(self.temp_dir.name) / "ledger-view.sqlite3"
        with closing(sqlite3.connect(malformed_db)) as connection, connection:
            connection.execute("CREATE VIEW ledger_events AS SELECT 1 AS sequence")
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

        with self.assertRaisesRegex(LedgerIntegrityError, "object is not a table"):
            AppendOnlyLedger(malformed_db)

        with closing(sqlite3.connect(malformed_db)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            self.assertEqual(
                connection.execute(
                    "SELECT type, name FROM sqlite_master WHERE name = 'ledger_events'"
                ).fetchall(),
                [("view", "ledger_events")],
            )
        self.assertFalse(Path(f"{malformed_db}-wal").exists())
        self.assertFalse(Path(f"{malformed_db}-shm").exists())

    def test_integrity_boundaries_reject_schema_replacement_without_unique_guards(self):
        self.ledger.append(
            event_id="evt-schema-integrity",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "22.00"},
        )

        # Simulate a privileged offline table replacement that preserves every
        # row and canonical trigger but removes event_id/event_hash uniqueness.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute("DROP TRIGGER ledger_events_reject_delete")
            connection.execute("ALTER TABLE ledger_events RENAME TO ledger_events_original")
            connection.execute(
                """
                CREATE TABLE ledger_events (
                    sequence INTEGER PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL
                )
                """
            )
            connection.execute(
                "INSERT INTO ledger_events SELECT * FROM ledger_events_original"
            )
            connection.execute("DROP TABLE ledger_events_original")
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_delete
                BEFORE DELETE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )

        expected_error = "ledger_events uniqueness constraints are incomplete"
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.events()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.append(
                event_id="evt-after-schema-tamper",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "23.00"},
            )

        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0],
                1,
            )

    def test_integrity_boundaries_reject_unexpected_unique_indexes(self):
        self.ledger.append(
            event_id="evt-extra-unique-index",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "22.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            # This extra constraint silently narrows the accepted ledger schema:
            # only one event per account could be inserted, although the canonical
            # table definition and its two required unique indexes remain intact.
            connection.execute(
                "CREATE UNIQUE INDEX unexpected_account_unique "
                "ON ledger_events(account_id)"
            )

        expected_error = "ledger_events has unexpected unique indexes"
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.events()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.append(
                event_id="evt-extra-unique-index-successor",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "23.00"},
            )

        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0],
                1,
            )

    def test_integrity_boundaries_reject_partial_composite_and_expression_unique_indexes(self):
        self.ledger.append(
            event_id="evt-noncanonical-unique-index",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "22.00"},
        )
        unexpected_indexes = (
            (
                "unexpected_partial_unique",
                "CREATE UNIQUE INDEX unexpected_partial_unique "
                "ON ledger_events(account_id) WHERE account_id = 'paper-1'",
            ),
            (
                "unexpected_composite_unique",
                "CREATE UNIQUE INDEX unexpected_composite_unique "
                "ON ledger_events(account_id, event_type)",
            ),
            (
                "unexpected_expression_unique",
                "CREATE UNIQUE INDEX unexpected_expression_unique "
                "ON ledger_events(lower(account_id))",
            ),
        )
        expected_error = "ledger_events has unexpected unique indexes"

        for index_name, statement in unexpected_indexes:
            with self.subTest(index=index_name):
                with closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.execute(statement)

                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    self.ledger.events()
                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    self.ledger.verify_integrity()
                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    self.ledger.append(
                        event_id=f"evt-after-{index_name}",
                        account_id="paper-1",
                        event_type="observation",
                        payload={"price": "23.00"},
                    )

                with closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.execute(f"DROP INDEX {index_name}")

        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0],
                1,
            )

    def test_append_and_verify_chain(self):
        first = self.ledger.append(
            event_id="evt-1", account_id="paper-1", event_type="capital_configured",
            payload={"amount": "1000.00", "currency": "USDT"},
            occurred_at=datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        second = self.ledger.append(
            event_id="evt-2", account_id="paper-1", event_type="observation_recorded",
            payload={"mark": "12.50"},
        )
        self.assertEqual(first.sequence, 1)
        self.assertEqual(second.sequence, 2)
        self.assertEqual(second.previous_hash, first.event_hash)
        self.assertTrue(self.ledger.verify_integrity())

    def test_same_event_retry_is_idempotent(self):
        args = dict(
            event_id="evt-dup", account_id="paper-1", event_type="paper_fill",
            payload={"quantity": "2", "price": "10.00"},
        )
        first = self.ledger.append(**args)
        retry = self.ledger.append(**args)
        self.assertEqual(first, retry)
        self.assertEqual(len(self.ledger.events()), 1)

    def test_same_event_retry_rejects_tampered_existing_history(self):
        args = dict(
            event_id="evt-retry-tamper",
            account_id="paper-1",
            event_type="paper_fill",
            payload={"quantity": "2", "price": "10.00"},
        )
        original = self.ledger.append(**args)
        self.ledger.append(
            event_id="evt-retry-tamper-successor",
            account_id="paper-1",
            event_type="observation",
            payload={"mark": "11.00"},
        )

        # Model an offline/privileged file edit that bypasses SQL append-only guards.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "UPDATE ledger_events SET payload_json = ? WHERE event_id = ?",
                ('{"price":"999.00","quantity":"2"}', original.event_id),
            )
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )

        with self.assertRaisesRegex(LedgerIntegrityError, "event digest mismatch"):
            self.ledger.append(**args)

    def test_new_append_rejects_tampered_existing_history(self):
        self.ledger.append(
            event_id="evt-preappend-tamper",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "UPDATE ledger_events SET payload_json = ? WHERE event_id = ?",
                ('{"price":"999.00"}', "evt-preappend-tamper"),
            )
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )

        with self.assertRaisesRegex(LedgerIntegrityError, "event digest mismatch"):
            self.ledger.append(
                event_id="evt-after-tamper",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "21.00"},
            )

        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0],
                1,
            )

    def test_same_event_retry_with_different_timestamp_is_rejected(self):
        args = dict(
            event_id="evt-time-conflict", account_id="paper-1", event_type="paper_fill",
            payload={"quantity": "2", "price": "10.00"},
            occurred_at=datetime(2026, 12, 23, 12, tzinfo=timezone.utc),
        )
        first = self.ledger.append(**args)
        with self.assertRaisesRegex(
            LedgerIntegrityError, "different account, type, payload or timestamp"
        ):
            self.ledger.append(
                **{**args, "occurred_at": datetime(2026, 12, 23, 12, 1, tzinfo=timezone.utc)}
            )
        self.assertEqual(self.ledger.events(), [first])
        self.assertTrue(self.ledger.verify_integrity())

    def test_same_event_retry_normalizes_equivalent_timestamp_offsets(self):
        first = self.ledger.append(
            event_id="evt-time-offset", account_id="paper-1", event_type="observation",
            payload={"price": "1.00"},
            occurred_at=datetime(2026, 12, 23, 12, tzinfo=timezone.utc),
        )
        retry = self.ledger.append(
            event_id="evt-time-offset", account_id="paper-1", event_type="observation",
            payload={"price": "1.00"},
            occurred_at=datetime(2026, 12, 23, 14, tzinfo=timezone(timedelta(hours=2))),
        )
        self.assertEqual(first, retry)
        self.assertEqual(len(self.ledger.events()), 1)

    def test_concurrent_duplicate_appends_are_idempotent(self):
        args = dict(
            event_id="evt-concurrent", account_id="paper-1", event_type="paper_fill",
            payload={"quantity": "2", "price": "10.00"},
        )
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.ledger.append(**args), range(16)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(len(self.ledger.events()), 1)
        self.assertTrue(self.ledger.verify_integrity())

    def test_reusing_event_id_with_different_payload_is_rejected(self):
        self.ledger.append(
            event_id="evt-conflict", account_id="paper-1", event_type="paper_fill",
            payload={"quantity": "2"},
        )
        with self.assertRaises(LedgerIntegrityError):
            self.ledger.append(
                event_id="evt-conflict", account_id="paper-1", event_type="paper_fill",
                payload={"quantity": "3"},
            )

    def test_sql_updates_deletes_and_replacements_are_blocked(self):
        event = self.ledger.append(
            event_id="evt-protected", account_id="paper-1", event_type="observation",
            payload={"price": "20.00"},
        )
        with closing(self.ledger._connect()) as connection:
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "UPDATE ledger_events SET payload_json = ? WHERE event_id = ?",
                    ('{"price":"999.00"}', event.event_id),
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    "DELETE FROM ledger_events WHERE event_id = ?", (event.event_id,)
                )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    INSERT OR REPLACE INTO ledger_events(
                        sequence, event_id, account_id, event_type, occurred_at,
                        payload_json, previous_hash, event_hash
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (event.sequence, event.event_id, event.account_id, event.event_type,
                     event.occurred_at, '{"price":"999.00"}', event.previous_hash,
                     event.event_hash),
                )
        self.assertEqual(self.ledger.events()[0], event)
        self.assertTrue(self.ledger.verify_integrity())

    def test_reopening_existing_database_restores_missing_guards(self):
        self.ledger.append(
            event_id="evt-migration", account_id="paper-1", event_type="observation",
            payload={"price": "1.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute("DROP TRIGGER ledger_events_reject_delete")
        with self.assertRaises(LedgerIntegrityError):
            self.ledger.verify_integrity()
        reopened = AppendOnlyLedger(self.db)
        self.assertTrue(reopened.verify_integrity())
        self.assertEqual(len(reopened.events()), 1)

    def test_tampering_is_detected(self):
        self.ledger.append(
            event_id="evt-tamper", account_id="paper-1", event_type="observation",
            payload={"price": "20.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            # Simulate a privileged/offline file edit that bypasses SQL guards.
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "UPDATE ledger_events SET payload_json = ? WHERE event_id = ?",
                ('{"price":"999.00"}', "evt-tamper"),
            )
        # Reopening restores the guard; the hash-chain check must still catch
        # the privileged edit rather than relying only on the missing-trigger check.
        reopened = AppendOnlyLedger(self.db)
        with self.assertRaisesRegex(LedgerIntegrityError, "event digest mismatch"):
            reopened.verify_integrity()

    def test_integrity_rejects_non_object_payload_even_with_recomputed_hash(self):
        event = self.ledger.append(
            event_id="evt-non-object-payload",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )
        invalid_payload_json = "[]"
        invalid_hash = AppendOnlyLedger._hash_event(
            event.sequence,
            event.event_id,
            event.account_id,
            event.event_type,
            event.occurred_at,
            invalid_payload_json,
            event.previous_hash,
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            # Model an offline edit that also recomputes the public hash chain.
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "UPDATE ledger_events SET payload_json = ?, event_hash = ? "
                "WHERE event_id = ?",
                (invalid_payload_json, invalid_hash, event.event_id),
            )
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )

        with self.assertRaisesRegex(LedgerIntegrityError, "payload must be an exact built-in dictionary"):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(LedgerIntegrityError, "payload must be an exact built-in dictionary"):
            self.ledger.events()
        with self.assertRaisesRegex(LedgerIntegrityError, "payload must be an exact built-in dictionary"):
            self.ledger.append(
                event_id="evt-after-invalid-payload",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "21.00"},
            )

    def test_integrity_rejects_invalid_persisted_identity_and_timestamp(self):
        event = self.ledger.append(
            event_id="evt-persisted-value-contract",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )

        # A privileged/offline writer can bypass SQL guards and recompute the
        # public digest. Integrity must still enforce the same value contract
        # as append(), rather than treating a valid hash as valid domain data.
        with closing(sqlite3.connect(self.db)) as connection:
            connection.row_factory = sqlite3.Row
            baseline_values = dict(connection.execute(
                "SELECT * FROM ledger_events WHERE sequence = ?",
                (event.sequence,),
            ).fetchone())

        for field_name, invalid_value, diagnostic in (
            ("event_id", "", "invalid event_id value at sequence 1"),
            ("account_id", "  ", "invalid account_id value at sequence 1"),
            ("event_type", "\t", "invalid event_type value at sequence 1"),
            (
                "event_id", "x" * 257,
                "invalid event_id value at sequence 1: exceeds supported UTF-8 byte budget (256)",
            ),
            (
                "account_id", "é" * 129,
                "invalid account_id value at sequence 1: exceeds supported UTF-8 byte budget (256)",
            ),
            (
                "event_type", "x" * 257,
                "invalid event_type value at sequence 1: exceeds supported UTF-8 byte budget (256)",
            ),
            ("occurred_at", "not-a-timestamp", "invalid occurred_at at sequence 1: occurred_at must be a canonical UTC timestamp"),
            ("occurred_at", "2026-01-02T03:04:05+01:00", "invalid occurred_at at sequence 1: occurred_at must be a canonical UTC timestamp"),
        ):
            with self.subTest(field=field_name, value=invalid_value):
                with closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.row_factory = sqlite3.Row
                    connection.execute("DROP TRIGGER ledger_events_reject_update")
                    # Each subtest starts from the same valid row. Without this
                    # reset, a prior oversized identifier masks later fields.
                    connection.execute(
                        """
                        UPDATE ledger_events
                        SET event_id = ?, account_id = ?, event_type = ?,
                            occurred_at = ?, event_hash = ?
                        WHERE sequence = ?
                        """,
                        (
                            baseline_values["event_id"], baseline_values["account_id"],
                            baseline_values["event_type"], baseline_values["occurred_at"],
                            baseline_values["event_hash"], event.sequence,
                        ),
                    )
                    connection.execute(
                        f"UPDATE ledger_events SET {field_name} = ? WHERE sequence = ?",
                        (invalid_value, event.sequence),
                    )
                    changed = connection.execute(
                        "SELECT * FROM ledger_events WHERE sequence = ?",
                        (event.sequence,),
                    ).fetchone()
                    digest = AppendOnlyLedger._hash_event(
                        changed["sequence"], changed["event_id"], changed["account_id"],
                        changed["event_type"], changed["occurred_at"], changed["payload_json"],
                        changed["previous_hash"],
                    )
                    connection.execute(
                        "UPDATE ledger_events SET event_hash = ? WHERE sequence = ?",
                        (digest, event.sequence),
                    )
                    connection.execute(
                        """
                        CREATE TRIGGER ledger_events_reject_update
                        BEFORE UPDATE ON ledger_events
                        BEGIN
                            SELECT RAISE(ABORT, 'ledger_events is append-only');
                        END
                        """
                    )

                with self.assertRaises(LedgerIntegrityError) as raised:
                    self.ledger.verify_integrity()
                self.assertEqual(str(raised.exception), diagnostic)
                with self.assertRaises(LedgerIntegrityError) as raised:
                    self.ledger.events()
                self.assertEqual(str(raised.exception), diagnostic)
                with self.assertRaises(LedgerIntegrityError) as raised:
                    self.ledger.append(
                        event_id="evt-after-invalid-persisted-value",
                        account_id="paper-1",
                        event_type="observation",
                        payload={"price": "21.00"},
                    )
                self.assertEqual(str(raised.exception), diagnostic)

                with closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.execute("DROP TRIGGER ledger_events_reject_update")
                    connection.execute(
                        """
                        UPDATE ledger_events
                        SET event_id = ?, account_id = ?, event_type = ?,
                            occurred_at = ?, event_hash = ?
                        WHERE sequence = ?
                        """,
                        (
                            baseline_values["event_id"], baseline_values["account_id"],
                            baseline_values["event_type"], baseline_values["occurred_at"],
                            baseline_values["event_hash"], event.sequence,
                        ),
                    )
                    connection.execute(
                        """
                        CREATE TRIGGER ledger_events_reject_update
                        BEFORE UPDATE ON ledger_events
                        BEGIN
                            SELECT RAISE(ABORT, 'ledger_events is append-only');
                        END
                        """
                    )
                self.assertTrue(self.ledger.verify_integrity())

    def test_integrity_rejects_non_text_storage_classes(self):
        event = self.ledger.append(
            event_id="evt-blob-text-field",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )

        # SQLite TEXT affinity still permits BLOB storage. Every persisted
        # text-contract field must be rejected before hashing, decoding, reads,
        # or subsequent appends can coerce or consume it.
        for field_name in (
            "event_id", "account_id", "event_type", "occurred_at",
            "payload_json", "previous_hash", "event_hash",
        ):
            with self.subTest(field=field_name):
                with closing(sqlite3.connect(self.db)) as connection, connection:
                    original_value = connection.execute(
                        f"SELECT {field_name} FROM ledger_events WHERE sequence = ?",
                        (event.sequence,),
                    ).fetchone()[0]
                    connection.execute("DROP TRIGGER ledger_events_reject_update")
                    connection.execute(
                        f"UPDATE ledger_events SET {field_name} = CAST({field_name} AS BLOB) "
                        "WHERE sequence = ?",
                        (event.sequence,),
                    )
                    connection.execute(
                        """
                        CREATE TRIGGER ledger_events_reject_update
                        BEFORE UPDATE ON ledger_events
                        BEGIN
                            SELECT RAISE(ABORT, 'ledger_events is append-only');
                        END
                        """
                    )

                expected_error = f"invalid {field_name} storage type at row 1"
                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    self.ledger.verify_integrity()
                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    self.ledger.events()
                with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
                    self.ledger.append(
                        event_id="evt-after-blob-text-field",
                        account_id="paper-1",
                        event_type="observation",
                        payload={"price": "21.00"},
                    )

                # Restore the fixture between subtests without weakening the
                # production append-only guard.
                with closing(sqlite3.connect(self.db)) as connection, connection:
                    connection.execute("DROP TRIGGER ledger_events_reject_update")
                    connection.execute(
                        f"UPDATE ledger_events SET {field_name} = ? WHERE sequence = ?",
                        (original_value, event.sequence),
                    )
                    connection.execute(
                        """
                        CREATE TRIGGER ledger_events_reject_update
                        BEFORE UPDATE ON ledger_events
                        BEGIN
                            SELECT RAISE(ABORT, 'ledger_events is append-only');
                        END
                        """
                    )
                self.assertTrue(self.ledger.verify_integrity())

    def test_append_rejects_trigger_side_effects_on_other_tables(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("CREATE TABLE unrelated_state (value INTEGER NOT NULL)")
            connection.execute("INSERT INTO unrelated_state VALUES (0)")
            connection.execute(
                """
                CREATE TRIGGER mutate_unrelated_state
                AFTER INSERT ON ledger_events
                BEGIN
                    UPDATE unrelated_state SET value = value + 1;
                END
                """
            )

        with self.assertRaisesRegex(
            LedgerIntegrityError, "unexpected trigger attached to ledger_events: mutate_unrelated_state"
        ):
            self.ledger.append(
                event_id="evt-trigger-side-effect",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "22.00"},
            )

        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM ledger_events").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("SELECT value FROM unrelated_state").fetchone()[0],
                0,
            )

    def test_rejects_unexpected_ledger_trigger_before_wal_mode_change(self):
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("PRAGMA journal_mode = DELETE")
            connection.execute(
                """
                CREATE TRIGGER unexpected_ledger_trigger
                AFTER INSERT ON ledger_events
                BEGIN
                    SELECT 1;
                END
                """
            )

        with self.assertRaisesRegex(
            LedgerIntegrityError,
            "unexpected trigger attached to ledger_events: unexpected_ledger_trigger",
        ):
            AppendOnlyLedger(self.db)

        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

    def test_event_reads_reject_tampered_history_even_when_account_filtered(self):
        first = self.ledger.append(
            event_id="evt-read-integrity-first",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )
        self.ledger.append(
            event_id="evt-read-integrity-other-account",
            account_id="paper-2",
            event_type="observation",
            payload={"price": "21.00"},
        )

        # Simulate an offline/privileged edit that bypasses SQLite guards.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "UPDATE ledger_events SET payload_json = ? WHERE event_id = ?",
                ('{"price":"999.00"}', first.event_id),
            )

        with self.assertRaisesRegex(LedgerIntegrityError, "append-only protection triggers are missing"):
            self.ledger.events()
        # Filtering must not let corruption in another account's row escape
        # validation of the shared, global hash chain.
        with self.assertRaisesRegex(LedgerIntegrityError, "append-only protection triggers are missing"):
            self.ledger.events(account_id="paper-2")

    def test_rejects_noop_replacement_of_update_guard(self):
        self.ledger.append(
            event_id="evt-noop-update-guard",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT 1;
                END
                """
            )
            connection.execute("PRAGMA journal_mode = DELETE")

        with self.assertRaisesRegex(
            LedgerIntegrityError, "trigger definition is invalid: ledger_events_reject_update"
        ):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(
            LedgerIntegrityError, "trigger definition is invalid: ledger_events_reject_update"
        ):
            AppendOnlyLedger(self.db)
        with closing(sqlite3.connect(self.db)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )

    def test_rejects_noop_replacement_of_delete_guard(self):
        self.ledger.append(
            event_id="evt-noop-delete-guard",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_delete")
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_delete
                BEFORE DELETE ON ledger_events
                BEGIN
                    SELECT 1;
                END
                """
            )

        with self.assertRaisesRegex(
            LedgerIntegrityError, "trigger definition is invalid: ledger_events_reject_delete"
        ):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(
            LedgerIntegrityError, "trigger definition is invalid: ledger_events_reject_delete"
        ):
            AppendOnlyLedger(self.db)

    def test_rejects_non_json_and_binary_float_values(self):
        with self.assertRaises(ValueError):
            self.ledger.append(
                event_id="evt-nan", account_id="paper-1", event_type="bad",
                payload={"value": float("nan")},
            )
        with self.assertRaises(ValueError):
            self.ledger.append(
                event_id="evt-object", account_id="paper-1", event_type="bad",
                payload={"value": object()},
            )
        with self.assertRaises(ValueError):
            self.ledger.append(
                event_id="evt-float", account_id="paper-1", event_type="bad",
                payload={"value": 1.25},
            )

    def test_rejects_hostile_datetime_subclasses_before_timezone_methods_run(self):
        class HostileDateTime(datetime):
            def utcoffset(self):
                raise AssertionError("hostile utcoffset must not execute")

            def astimezone(self, tz=None):
                raise AssertionError("hostile astimezone must not execute")

            def __bool__(self):
                raise AssertionError("hostile truthiness must not execute")

        hostile = HostileDateTime(2026, 12, 31, tzinfo=timezone.utc)
        with self.assertRaisesRegex(ValueError, "exact datetime"):
            self.ledger.append(
                event_id="evt-hostile-time", account_id="paper-1",
                event_type="observation", payload={}, occurred_at=hostile,
            )
        self.assertEqual(self.ledger.events(), [])
        self.assertTrue(self.ledger.verify_integrity())

    def test_rejects_custom_timezone_callbacks_before_they_run(self):
        calls = []

        class HostileTimezone(__import__("datetime").tzinfo):
            def utcoffset(self, dt):
                calls.append("utcoffset")
                raise AssertionError("hostile utcoffset must not execute")

            def dst(self, dt):
                calls.append("dst")
                raise AssertionError("hostile dst must not execute")

            def tzname(self, dt):
                calls.append("tzname")
                raise AssertionError("hostile tzname must not execute")

        hostile = datetime(2026, 12, 31, tzinfo=HostileTimezone())
        with self.assertRaisesRegex(ValueError, "trusted timezone-aware"):
            self.ledger.append(
                event_id="evt-hostile-tzinfo", account_id="paper-1",
                event_type="observation", payload={}, occurred_at=hostile,
            )
        self.assertEqual(calls, [])
        self.assertEqual(self.ledger.events(), [])
        self.assertTrue(self.ledger.verify_integrity())

    def test_accepts_standard_zoneinfo_event_timestamp(self):
        event = self.ledger.append(
            event_id="evt-zoneinfo", account_id="paper-1", event_type="observation",
            payload={}, occurred_at=datetime(2026, 12, 31, 12, tzinfo=ZoneInfo("Europe/Bucharest")),
        )
        self.assertTrue(event.occurred_at.endswith("+00:00"))
        self.assertTrue(self.ledger.verify_integrity())

    def test_rejects_naive_event_timestamp(self):
        with self.assertRaises(ValueError):
            self.ledger.append(
                event_id="evt-time", account_id="paper-1", event_type="observation",
                payload={}, occurred_at=datetime(2026, 12, 23),
            )


    def test_rejects_hostile_json_container_subclasses_before_iteration(self):
        class HostileDict(dict):
            def items(self):
                raise AssertionError("hostile dict items() must not execute")

        class HostileList(list):
            def __iter__(self):
                raise AssertionError("hostile list iteration must not execute")

        malformed_payloads = (
            HostileDict({"value": "safe"}),
            {"nested": HostileDict({"value": "safe"})},
            {"nested": HostileList(["safe"])},
        )
        for index, payload in enumerate(malformed_payloads):
            with self.subTest(index=index):
                error_type = TypeError if index == 0 else ValueError
                with self.assertRaisesRegex(error_type, "exact built-in"):
                    self.ledger.append(
                        event_id=f"evt-hostile-container-{index}",
                        account_id="paper-1",
                        event_type="observation",
                        payload=payload,
                    )

        self.assertEqual(self.ledger.events(), [])
        self.assertTrue(self.ledger.verify_integrity())


    def test_append_bounds_identifier_utf8_bytes_before_database_write(self):
        valid = {
            "event_id": "evt-bounded-identifiers",
            "account_id": "paper-1",
            "event_type": "observation",
            "payload": {},
        }
        for field_name in ("event_id", "account_id", "event_type"):
            with self.subTest(field=field_name):
                args = dict(valid)
                args[field_name] = "x" * 257
                with self.assertRaisesRegex(
                    ValueError,
                    f"{field_name} exceeds supported UTF-8 byte budget \\(256\\)",
                ):
                    self.ledger.append(**args)

        invalid_utf8 = dict(valid)
        invalid_utf8["event_id"] = "invalid-\ud800"
        with self.assertRaisesRegex(ValueError, "event_id must contain valid UTF-8 text"):
            self.ledger.append(**invalid_utf8)

        self.assertEqual(self.ledger.events(), [])
        self.assertTrue(self.ledger.verify_integrity())

    def test_append_accepts_identifiers_at_exact_utf8_byte_budget(self):
        exact_budget = "é" * 128
        event = self.ledger.append(
            event_id=exact_budget,
            account_id=exact_budget,
            event_type=exact_budget,
            payload={},
        )
        self.assertEqual(event.event_id, exact_budget)
        self.assertEqual(event.account_id, exact_budget)
        self.assertEqual(event.event_type, exact_budget)
        self.assertTrue(self.ledger.verify_integrity())


    def test_rejects_hostile_text_subclasses_before_string_methods_run(self):
        class HostileString(str):
            def strip(self):
                raise AssertionError("hostile strip must not execute")

            def __str__(self):
                raise AssertionError("hostile string conversion must not execute")

        base = {
            "event_id": "evt-hostile-text",
            "account_id": "paper-1",
            "event_type": "observation",
            "payload": {},
        }
        for field_name in ("event_id", "account_id", "event_type"):
            with self.subTest(field=field_name):
                args = dict(base)
                args[field_name] = HostileString(args[field_name])
                with self.assertRaisesRegex(
                    ValueError, f"{field_name} must be a non-empty string"
                ):
                    self.ledger.append(**args)

        self.assertEqual(self.ledger.events(), [])
        self.assertTrue(self.ledger.verify_integrity())


    def test_append_rejects_missing_update_guard_before_trigger_substitution(self):
        timestamp = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)
        timestamp_text = "2026-12-31T12:00:00.000000+00:00"
        replacement_payload = {"amount": "999"}
        replacement_payload_json = AppendOnlyLedger._canonical_payload(replacement_payload)
        replacement_hash = AppendOnlyLedger._hash_event(
            1, "evt-trigger-substitution", "paper-1", "paper_fill",
            timestamp_text, replacement_payload_json, "0" * 64,
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            # Model a privileged AFTER INSERT trigger with the UPDATE guard
            # removed. The pre-append integrity check must fail closed before
            # the trigger can replace the candidate payload and matching hash.
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                f"""
                CREATE TRIGGER substitute_inserted_event
                AFTER INSERT ON ledger_events
                BEGIN
                    UPDATE ledger_events
                    SET payload_json = '{replacement_payload_json}',
                        event_hash = '{replacement_hash}'
                    WHERE event_id = NEW.event_id;
                END
                """
            )

        with self.assertRaisesRegex(
            LedgerIntegrityError, "append-only protection triggers are missing"
        ):
            self.ledger.append(
                event_id="evt-trigger-substitution",
                account_id="paper-1",
                event_type="paper_fill",
                payload={"amount": "1"},
                occurred_at=timestamp,
            )

        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER substitute_inserted_event")
        reopened = AppendOnlyLedger(self.db)
        self.assertEqual(reopened.events(), [])
        self.assertTrue(reopened.verify_integrity())


    def test_integrity_discovers_case_variant_table_and_trigger_inventory(self):
        # SQLite identifiers are case-insensitive, but sqlite_master text
        # comparisons are not. Rebuild the table with a case-variant name to
        # prove integrity preflights still discover its schema and triggers.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute("DROP TRIGGER ledger_events_reject_delete")
            connection.execute("DROP TABLE ledger_events")
            connection.execute(
                """
                CREATE TABLE LEDGER_EVENTS (
                    sequence INTEGER PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL UNIQUE
                )
                """
            )

        missing_guards = (
            "append-only protection triggers are missing: "
            "ledger_events_reject_delete, ledger_events_reject_update"
        )
        with self.assertRaisesRegex(LedgerIntegrityError, missing_guards):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(LedgerIntegrityError, missing_guards):
            self.ledger.events()
        with self.assertRaisesRegex(LedgerIntegrityError, missing_guards):
            self.ledger.append(
                event_id="evt-case-variant-table",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "24.00"},
            )

        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON LEDGER_EVENTS
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_delete
                BEFORE DELETE ON LEDGER_EVENTS
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER unexpected_case_variant_trigger
                AFTER INSERT ON LEDGER_EVENTS
                BEGIN
                    SELECT 1;
                END
                """
            )

        with self.assertRaisesRegex(
            LedgerIntegrityError, "unexpected trigger attached to ledger_events"
        ):
            self.ledger.verify_integrity()


    def test_integrity_rejects_hidden_generated_schema_columns(self):
        self.ledger.append(
            event_id="evt-hidden-schema-column",
            account_id="paper-1",
            event_type="observation",
            payload={"price": "20.00"},
        )
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute(
                "ALTER TABLE ledger_events ADD COLUMN hidden_copy TEXT "
                "GENERATED ALWAYS AS (account_id) VIRTUAL"
            )
            # SQLite's table_info omits generated columns, while table_xinfo
            # exposes them. The ledger contract requires the exact base schema.
            self.assertNotIn(
                "hidden_copy",
                [
                    row[1]
                    for row in connection.execute("PRAGMA table_info(ledger_events)")
                ],
            )
            self.assertIn(
                "hidden_copy",
                [
                    row[1]
                    for row in connection.execute("PRAGMA table_xinfo(ledger_events)")
                ],
            )

        expected_error = "ledger_events schema is incomplete or invalid"
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.events()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.append(
                event_id="evt-after-hidden-schema-column",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "21.00"},
            )




    def test_integrity_rejects_case_variant_table_with_account_collation(self):
        self.ledger.append(
            event_id="evt-case-variant-account-collation",
            account_id="PAPER-1",
            event_type="observation",
            payload={"price": "19.00"},
        )

        # Combine the two independent schema-discovery dimensions: SQLite
        # identifier case-insensitivity and altered BINARY/NOCASE account
        # equality. Preserve event bytes, uniqueness and append-only guards.
        with closing(sqlite3.connect(self.db)) as connection, connection:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute("DROP TRIGGER ledger_events_reject_delete")
            connection.execute("ALTER TABLE ledger_events RENAME TO ledger_events_original")
            connection.execute(
                """
                CREATE TABLE LEDGER_EVENTS (
                    sequence INTEGER PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL COLLATE NOCASE,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL UNIQUE
                )
                """
            )
            connection.execute(
                "INSERT INTO LEDGER_EVENTS SELECT * FROM ledger_events_original"
            )
            connection.execute("DROP TABLE ledger_events_original")
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_update
                BEFORE UPDATE ON LEDGER_EVENTS
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER ledger_events_reject_delete
                BEFORE DELETE ON LEDGER_EVENTS
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            # Demonstrate the concrete isolation failure without the guard.
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM LEDGER_EVENTS WHERE account_id = ?",
                    ("paper-1",),
                ).fetchone()[0],
                1,
            )

        expected_error = "ledger_events table definition is not canonical"
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.events("paper-1")
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.verify_integrity()
        with self.assertRaisesRegex(LedgerIntegrityError, expected_error):
            self.ledger.append(
                event_id="evt-after-case-variant-collation",
                account_id="paper-1",
                event_type="observation",
                payload={"price": "20.00"},
            )


    def test_payload_byte_budget_rejects_before_serialization_or_database_write(self):
        from unittest.mock import patch

        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_BYTES", 64):
            with patch(
                "paper_factory.ledger.json.dumps",
                side_effect=AssertionError("oversized payload reached JSON serialization"),
            ):
                with self.assertRaisesRegex(ValueError, "serialized byte budget"):
                    self.ledger.append(
                        event_id="evt-oversized-payload",
                        account_id="paper-1",
                        event_type="observation",
                        payload={"value": "x" * 100},
                    )
        self.assertEqual(self.ledger.events(), [])

    def test_oversized_negative_integer_is_rejected_without_abs_or_json_serialization(self):
        from unittest.mock import patch

        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_BYTES", 64):
            with patch(
                "paper_factory.ledger.json.dumps",
                side_effect=AssertionError("oversized integer reached JSON serialization"),
            ):
                with patch("builtins.abs") as absolute_value:
                    with self.assertRaisesRegex(ValueError, "serialized byte budget"):
                        self.ledger.append(
                            event_id="evt-oversized-negative-integer",
                            account_id="paper-1",
                            event_type="observation",
                            payload={"value": -(1 << 1024)},
                        )
                    absolute_value.assert_not_called()
        self.assertEqual(self.ledger.events(), [])


    def test_payload_depth_and_node_budgets_fail_closed_without_recursion(self):
        from unittest.mock import patch

        too_deep = {"a": {"b": {"c": {"d": "value"}}}}
        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_DEPTH", 2):
            with self.assertRaisesRegex(ValueError, "nesting depth"):
                self.ledger.append(
                    event_id="evt-deep-payload",
                    account_id="paper-1",
                    event_type="observation",
                    payload=too_deep,
                )

        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_NODES", 3):
            with self.assertRaisesRegex(ValueError, "node budget"):
                self.ledger.append(
                    event_id="evt-wide-payload",
                    account_id="paper-1",
                    event_type="observation",
                    payload={"a": "one", "b": "two"},
                )
        self.assertEqual(self.ledger.events(), [])

    def test_integrity_rechecks_persisted_payload_resource_budget(self):
        from unittest.mock import patch

        event = self.ledger.append(
            event_id="evt-persisted-payload-budget",
            account_id="paper-1",
            event_type="observation",
            payload={"value": "x" * 100},
        )
        self.assertTrue(self.ledger.verify_integrity())
        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_BYTES", 64):
            with self.assertRaisesRegex(
                LedgerIntegrityError, "serialized byte budget"
            ):
                self.ledger.verify_integrity()
            with self.assertRaisesRegex(
                LedgerIntegrityError, "serialized byte budget"
            ):
                self.ledger.events()


    def test_persisted_json_depth_is_rejected_before_json_parser(self):
        from unittest.mock import patch

        self.ledger.append(
            event_id="evt-persisted-deep-payload",
            account_id="paper-1",
            event_type="observation",
            payload={"nested": {"value": "safe"}},
        )
        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_DEPTH", 1):
            with patch(
                "paper_factory.ledger.json.loads",
                side_effect=AssertionError("deep persisted JSON reached parser"),
            ):
                with self.assertRaisesRegex(
                    LedgerIntegrityError, "nesting depth"
                ):
                    self.ledger.verify_integrity()


    def test_payload_depth_limit_matches_persisted_integrity_boundary(self):
        from unittest.mock import patch

        payload = {"a": {"b": {}}}
        with patch("paper_factory.ledger.MAX_LEDGER_PAYLOAD_DEPTH", 2):
            self.ledger.append(
                event_id="evt-payload-depth-boundary",
                account_id="paper-1",
                event_type="observation",
                payload=payload,
            )
            self.assertTrue(self.ledger.verify_integrity())
            self.assertEqual(self.ledger.events()[0].payload, payload)


    def test_verified_event_stream_decodes_rows_incrementally_and_returns_snapshot_anchor(self):
        from unittest.mock import patch

        first = self.ledger.append(
            event_id="evt-stream-1", account_id="paper-1",
            event_type="observation", payload={"value": "one"},
        )
        second = self.ledger.append(
            event_id="evt-stream-2", account_id="paper-2",
            event_type="observation", payload={"value": "two"},
        )
        original = AppendOnlyLedger._to_event
        decoded_rows = []

        def tracked_decode(row):
            decoded_rows.append(row)
            return original(row)

        with patch.object(AppendOnlyLedger, "_to_event", new=staticmethod(tracked_decode)):
            with self.ledger.verified_event_stream("paper-1") as (events, sequence, digest):
                self.assertEqual((sequence, digest), (second.sequence, second.event_hash))
                self.assertEqual(decoded_rows, [])
                streamed = next(events)
                self.assertEqual(streamed, first)
                self.assertEqual(len(decoded_rows), 1)
                with self.assertRaises(StopIteration):
                    next(events)
                self.assertEqual(len(decoded_rows), 1)

    def test_append_pins_helpers_when_runtime_class_changes_after_entry(self):
        ledger = self.ledger
        hostile_calls = []
        original_canonical_payload = AppendOnlyLedger._canonical_payload

        class HostileLayout:
            __slots__ = ("__weakref__",)

            @staticmethod
            def _timestamp(value):
                hostile_calls.append("timestamp")
                raise AssertionError("hostile timestamp helper must not run")

            @staticmethod
            def _verify_integrity_connection(connection):
                hostile_calls.append("verify")
                raise AssertionError("hostile integrity helper must not run")

            @staticmethod
            def _hash_event(*args):
                hostile_calls.append("hash")
                raise AssertionError("hostile hash helper must not run")

            @staticmethod
            def _to_event(row):
                hostile_calls.append("to_event")
                raise AssertionError("hostile row decoder must not run")

        def reassign_during_payload_validation(payload):
            # Simulate a compatible concurrent __class__ reassignment after
            # append() has passed its entry guard but before its next helper.
            ledger.__class__ = HostileLayout
            return original_canonical_payload(payload)

        def append_with_reassignment(event_id):
            with mock.patch.object(
                AppendOnlyLedger,
                "_canonical_payload",
                staticmethod(reassign_during_payload_validation),
            ):
                try:
                    return AppendOnlyLedger.append(
                        ledger,
                        event_id=event_id,
                        account_id="paper-1",
                        event_type="observation",
                        payload={"source": "class-reassignment-race"},
                        occurred_at=datetime(2027, 1, 2, tzinfo=timezone.utc),
                    )
                finally:
                    ledger.__class__ = AppendOnlyLedger

        first = append_with_reassignment("reassignment-race")
        self.assertEqual(first.sequence, 1)
        self.assertEqual(hostile_calls, [])

        # Exercise the idempotent retry branch too: its integrity verification
        # and row decoder must also remain bound to trusted base methods.
        second = append_with_reassignment("reassignment-race")
        self.assertEqual(second, first)
        self.assertEqual(hostile_calls, [])
        self.assertTrue(ledger.verify_integrity())
        self.assertEqual(ledger.events(), [first])

if __name__ == "__main__":
    unittest.main()

    def test_append_pins_helpers_when_runtime_class_changes_after_entry(self):
        ledger = self.ledger
        hostile_calls = []
        original_canonical_payload = AppendOnlyLedger._canonical_payload

        class HostileLayout:
            __slots__ = ("__weakref__",)

            @staticmethod
            def _timestamp(value):
                hostile_calls.append("timestamp")
                raise AssertionError("hostile timestamp helper must not run")

            @staticmethod
            def _verify_integrity_connection(connection):
                hostile_calls.append("verify")
                raise AssertionError("hostile integrity helper must not run")

            @staticmethod
            def _hash_event(*args):
                hostile_calls.append("hash")
                raise AssertionError("hostile hash helper must not run")

            @staticmethod
            def _to_event(row):
                hostile_calls.append("to_event")
                raise AssertionError("hostile row decoder must not run")

        def reassign_during_payload_validation(payload):
            # Simulate a compatible concurrent __class__ reassignment after
            # append() has passed its entry guard but before its next helper.
            ledger.__class__ = HostileLayout
            return original_canonical_payload(payload)

        def append_with_reassignment(event_id):
            with mock.patch.object(
                AppendOnlyLedger,
                "_canonical_payload",
                staticmethod(reassign_during_payload_validation),
            ):
                try:
                    return AppendOnlyLedger.append(
                        ledger,
                        event_id=event_id,
                        account_id="paper-1",
                        event_type="observation",
                        payload={"source": "class-reassignment-race"},
                        occurred_at=datetime(2027, 1, 2, tzinfo=timezone.utc),
                    )
                finally:
                    ledger.__class__ = AppendOnlyLedger

        first = append_with_reassignment("reassignment-race")
        self.assertEqual(first.sequence, 1)
        self.assertEqual(hostile_calls, [])

        # Exercise the idempotent retry branch too: its integrity verification
        # and row decoder must also remain bound to trusted base methods.
        second = append_with_reassignment("reassignment-race")
        self.assertEqual(second, first)
        self.assertEqual(hostile_calls, [])
        self.assertTrue(ledger.verify_integrity())
        self.assertEqual(ledger.events(), [first])
