import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from paper_factory.sessions import SessionStore


class SequenceRandom:
    def __init__(self, values):
        self.values = iter(values)
        self.calls = 0

    def __call__(self, upper_bound):
        self.calls += 1
        value = next(self.values)
        if not 0 <= value < upper_bound:
            raise AssertionError("test random value outside requested range")
        return value


class CountingRandom:
    def __init__(self, value=0):
        self.value = value
        self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, upper_bound):
        with self.lock:
            self.calls += 1
            return self.value


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db = Path(self.temp_dir.name) / "sessions.sqlite3"

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_exact_mapping(self):
        for raw, expected_draw, expected_orientation in (
            (0, 1, "creation"),
            (1, 2, "destruction"),
            (2, 3, "destruction"),
        ):
            with self.subTest(raw=raw):
                store = SessionStore(self.db, randbelow=SequenceRandom([raw]))
                session = store.assign(f"session-{raw}")
                self.assertEqual(session.draw, expected_draw)
                self.assertEqual(session.orientation, expected_orientation)

    def test_retry_reuses_persisted_assignment_without_redraw(self):
        random_source = SequenceRandom([0, 2])
        store = SessionStore(self.db, randbelow=random_source)
        first = store.assign("daily-2026-12-23")
        retry = store.assign("daily-2026-12-23")
        self.assertEqual(first, retry)
        self.assertEqual(random_source.calls, 1)

    def test_distinct_sessions_draw_independently(self):
        random_source = SequenceRandom([0, 2])
        store = SessionStore(self.db, randbelow=random_source)
        a = store.assign("session-a")
        b = store.assign("session-b")
        self.assertEqual((a.draw, b.draw), (1, 3))
        self.assertEqual(random_source.calls, 2)

    def test_assignment_survives_new_store_instance(self):
        first_store = SessionStore(self.db, randbelow=SequenceRandom([1]))
        first = first_store.assign("persistent-session")
        second_store = SessionStore(self.db, randbelow=SequenceRandom([0]))
        second = second_store.assign("persistent-session")
        self.assertEqual(first, second)

    def test_concurrent_retries_persist_exactly_one_draw(self):
        random_source = CountingRandom(2)
        store = SessionStore(self.db, randbelow=random_source)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: store.assign("concurrent-session"), range(16)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual(results[0].draw, 3)
        self.assertEqual(random_source.calls, 1)

    def test_rejects_bad_random_source_output(self):
        store = SessionStore(self.db, randbelow=lambda _: 3)
        with self.assertRaises(RuntimeError):
            store.assign("invalid-draw")

    def test_rejects_naive_timestamp(self):
        store = SessionStore(self.db, randbelow=SequenceRandom([0]))
        with self.assertRaises(ValueError):
            store.assign("naive-time", datetime(2026, 12, 23))


if __name__ == "__main__":
    unittest.main()
