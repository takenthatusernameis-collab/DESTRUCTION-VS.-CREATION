import json
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from paper_factory.polymarket_history import PriceHistoryPoint, PriceHistoryQuery
from paper_factory.polymarket_history_store import PriceHistoryDatasetStore
from paper_factory.polymarket_history_resume import (
    PriceHistoryCheckpointError, PriceHistoryCheckpointStore,
    ResumablePolymarketPriceHistoryClient,
)


class Response:
    def __init__(self, payload, url):
        self.body = json.dumps(payload).encode()
        self.url = url
        self.headers = {"Content-Type": "application/json"}
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def geturl(self): return self.url
    def read(self, size=-1): return self.body[:size]


class Opener:
    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []
    def __call__(self, request, timeout):
        self.requests.append(request)
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return Response(page, request.full_url)


def row(timestamp, price):
    return {"timestamp":timestamp,"price":price,"resolution_seconds":60}


class ResumableHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.checkpoints = PriceHistoryCheckpointStore(root/"checkpoint.sqlite")
        self.datasets = PriceHistoryDatasetStore(root/"datasets.sqlite")
        self.query = PriceHistoryQuery("token-123",interval="1d")

    def test_interrupted_scan_resumes_at_last_committed_opaque_cursor(self):
        first_opener = Opener([
            {"data":[row(100,"0.4")],"pagination":{"next_cursor":"opaque+/next=="}},
            RuntimeError("simulated network interruption"),
        ])
        first = ResumablePolymarketPriceHistoryClient(
            checkpoint_store=self.checkpoints,dataset_store=self.datasets,opener=first_opener
        )
        with self.assertRaisesRegex(RuntimeError,"interruption"):
            first.fetch_to_store(self.query)
        saved = self.checkpoints.snapshot(self.query)
        self.assertEqual(saved["page_count"],1)
        self.assertEqual(saved["next_cursor"],"opaque+/next==")
        self.assertEqual([p.timestamp for p in saved["points"]],[100])

        second_opener = Opener([
            {"data":[row(200,"0.6")],"pagination":{"next_cursor":None}}
        ])
        second = ResumablePolymarketPriceHistoryClient(
            checkpoint_store=self.checkpoints,dataset_store=self.datasets,opener=second_opener
        )
        result = second.fetch_to_store(self.query)
        self.assertEqual(len(second_opener.requests),1)
        self.assertIn("cursor=opaque%2B%2Fnext%3D%3D",second_opener.requests[0].full_url)
        self.assertEqual([p.timestamp for p in result.points],[100,200])
        self.assertEqual(result.coverage.pages,2)
        self.assertEqual(result.coverage.cursor_chain,("opaque+/next==",))
        self.assertEqual(len(self.datasets.load_points(result.dataset_id)),2)
        self.assertEqual(self.checkpoints.integrity_check(),"ok")

    def _checkpoint_point(self, **overrides):
        values = {
            "token_id": self.query.token_id,
            "timestamp": 100,
            "price": Decimal("0.4"),
            "resolution_seconds": 60,
            "retrieved_at": datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc),
            "response_sha256": "a" * 64,
            "page_index": 0,
        }
        values.update(overrides)
        return PriceHistoryPoint(**values)

    def test_append_page_rejects_malformed_point_scalars_at_trust_boundary(self):
        malformed = (
            {"timestamp": True},
            {"timestamp": 100.0},
            {"resolution_seconds": True},
            {"resolution_seconds": 0},
            {"resolution_seconds": -1},
            {"price": 0.4},
            {"price": "0.4"},
        )
        retrieved_at = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        for index, fields in enumerate(malformed):
            with self.subTest(fields=fields):
                point = self._checkpoint_point()
                for name, value in fields.items():
                    object.__setattr__(point, name, value)
                with self.assertRaises(PriceHistoryCheckpointError):
                    self.checkpoints.append_page(
                        self.query, page_index=0, cursor_in=None, cursor_out=None,
                        response_sha256="a" * 64, retrieved_at=retrieved_at,
                        points=(point,),
                    )
                self.assertEqual(self.checkpoints.snapshot(self.query)["page_count"], 0)

    def test_append_page_rejects_future_and_out_of_window_observations_before_commit(self):
        retrieved_at = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        invalid_cases = (
            (PriceHistoryQuery("token-123", start=1000, end=2000), 999),
            (PriceHistoryQuery("token-123", start=1000, end=2000), 2000),
            (PriceHistoryQuery("token-123", as_of=100), 101),
            (self.query, 2_000_000_000),
        )
        for query, timestamp in invalid_cases:
            with self.subTest(query=query.params(), timestamp=timestamp):
                point = self._checkpoint_point(timestamp=timestamp)
                with self.assertRaisesRegex(
                    PriceHistoryCheckpointError, "identity/provenance/schema"
                ):
                    self.checkpoints.append_page(
                        query, page_index=0, cursor_in=None,
                        cursor_out="must-not-advance",
                        response_sha256="a" * 64, retrieved_at=retrieved_at,
                        points=(point,),
                    )
                with closing(self.checkpoints._connect()) as db:
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM history_runs").fetchone()[0], 0
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM history_pages").fetchone()[0], 0
                    )

    def test_append_page_rejects_mutated_point_provenance(self):
        retrieved_at = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        point = self._checkpoint_point()
        object.__setattr__(point, "retrieved_at", datetime(2026, 12, 30, 21, 0))
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "identity/provenance/schema"):
            self.checkpoints.append_page(
                self.query, page_index=0, cursor_in=None, cursor_out=None,
                response_sha256="a" * 64, retrieved_at=retrieved_at,
                points=(point,),
            )
        self.assertEqual(self.checkpoints.snapshot(self.query)["page_count"], 0)

    def test_append_page_rejects_hostile_timezone_before_callbacks_or_persistence(self):
        from datetime import tzinfo

        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, dt):
                calls.append("utcoffset")
                raise AssertionError("hostile utcoffset must not execute")

            def dst(self, dt):
                calls.append("dst")
                raise AssertionError("hostile dst must not execute")

            def tzname(self, dt):
                calls.append("tzname")
                raise AssertionError("hostile tzname must not execute")

        hostile = datetime(2026, 12, 30, 21, 0, tzinfo=HostileTimezone())
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "invalid page provenance"):
            self.checkpoints.append_page(
                self.query, page_index=0, cursor_in=None, cursor_out=None,
                response_sha256="a" * 64, retrieved_at=hostile, points=(),
            )
        self.assertEqual(calls, [])
        with closing(self.checkpoints._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history_runs").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history_pages").fetchone()[0], 0)

        valid_retrieved = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        point = self._checkpoint_point()
        object.__setattr__(point, "retrieved_at", hostile)
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "identity/provenance/schema"):
            self.checkpoints.append_page(
                self.query, page_index=0, cursor_in=None, cursor_out=None,
                response_sha256="a" * 64, retrieved_at=valid_retrieved,
                points=(point,),
            )
        self.assertEqual(calls, [])
        self.assertEqual(self.checkpoints.snapshot(self.query)["page_count"], 0)

    def test_append_page_rejects_datetime_subclass_before_callbacks(self):
        calls = []

        class HostileDateTime(datetime):
            def utcoffset(self):
                calls.append("utcoffset")
                raise AssertionError("hostile datetime method must not execute")

        hostile = HostileDateTime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "invalid page provenance"):
            self.checkpoints.append_page(
                self.query, page_index=0, cursor_in=None, cursor_out=None,
                response_sha256="a" * 64, retrieved_at=hostile, points=(),
            )
        self.assertEqual(calls, [])
        self.assertEqual(self.checkpoints.snapshot(self.query)["page_count"], 0)

    def test_append_page_accepts_standard_iana_timezone(self):
        from zoneinfo import ZoneInfo

        retrieved_at = datetime(2026, 12, 30, 21, 0, tzinfo=ZoneInfo("Europe/Bucharest"))
        point = self._checkpoint_point(retrieved_at=retrieved_at)
        self.assertTrue(self.checkpoints.append_page(
            self.query, page_index=0, cursor_in=None, cursor_out=None,
            response_sha256="a" * 64, retrieved_at=retrieved_at, points=(point,),
        ))
        saved = self.checkpoints.snapshot(self.query)
        self.assertEqual(saved["point_count"], 1)
        self.assertEqual(saved["points"][0].retrieved_at, retrieved_at)

    def test_snapshot_rejects_tampered_persisted_point_values_and_provenance(self):
        retrieved_at = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        point = PriceHistoryPoint(
            self.query.token_id, 100, Decimal("0.4"), 60, retrieved_at,
            "a" * 64, 0,
        )
        self.checkpoints.append_page(
            self.query, page_index=0, cursor_in=None, cursor_out=None,
            response_sha256="a" * 64, retrieved_at=retrieved_at, points=(point,),
        )
        run_id = self.checkpoints.snapshot(self.query)["run_id"]
        with closing(self.checkpoints._connect()) as db:
            db.execute(
                "UPDATE history_points SET price=? WHERE run_id=?",
                ("1.01", run_id),
            )
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "semantic integrity"):
            self.checkpoints.snapshot(self.query)

    def test_snapshot_rejects_checkpoint_counter_and_cursor_tampering(self):
        retrieved_at = datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc)
        point = PriceHistoryPoint(
            self.query.token_id, 100, Decimal("0.4"), 60, retrieved_at,
            "b" * 64, 0,
        )
        self.checkpoints.append_page(
            self.query, page_index=0, cursor_in=None, cursor_out="opaque-next",
            response_sha256="b" * 64, retrieved_at=retrieved_at, points=(point,),
        )
        run_id = self.checkpoints.snapshot(self.query)["run_id"]
        with closing(self.checkpoints._connect()) as db:
            db.execute(
                "UPDATE history_runs SET point_count=point_count+1 WHERE run_id=?",
                (run_id,),
            )
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "semantic integrity"):
            self.checkpoints.snapshot(self.query)

    def test_snapshot_rejects_mutated_frozen_query_before_creating_checkpoint(self):
        query = PriceHistoryQuery("token-123", interval="1d")
        object.__setattr__(query, "token_id", "")
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "query failed trust-boundary"):
            self.checkpoints.snapshot(query)
        with closing(self.checkpoints._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history_runs").fetchone()[0], 0)

    def test_append_page_rejects_mutated_frozen_query_before_persistence(self):
        query = PriceHistoryQuery("token-123", interval="1d")
        object.__setattr__(query, "bucket_seconds", True)
        with self.assertRaisesRegex(PriceHistoryCheckpointError, "query failed trust-boundary"):
            self.checkpoints.append_page(
                query, page_index=0, cursor_in=None, cursor_out=None,
                response_sha256="a" * 64,
                retrieved_at=datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc),
                points=(),
            )
        with closing(self.checkpoints._connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM history_runs").fetchone()[0], 0)

    def test_query_identity_is_separate_and_immutable_per_run(self):
        one = self.checkpoints.snapshot(self.query)
        other_query = PriceHistoryQuery("different-token",interval="1d")
        two = self.checkpoints.snapshot(other_query)
        self.assertNotEqual(one["run_id"],two["run_id"])
        self.assertEqual(one["page_count"],0)
        self.assertEqual(two["page_count"],0)

    def test_rejects_cursor_loop_across_resume_boundary(self):
        first = Opener([
            {"data":[row(100,"0.4")],"pagination":{"next_cursor":"loop"}},
            RuntimeError("simulated network interruption"),
        ])
        client = ResumablePolymarketPriceHistoryClient(
            checkpoint_store=self.checkpoints,dataset_store=self.datasets,opener=first
        )
        with self.assertRaises(RuntimeError):
            client.fetch_to_store(self.query)
        second = Opener([{"data":[row(200,"0.5")],"pagination":{"next_cursor":"loop"}}])
        resumed = ResumablePolymarketPriceHistoryClient(
            checkpoint_store=self.checkpoints,dataset_store=self.datasets,opener=second
        )
        with self.assertRaisesRegex(ValueError,"cursor loop"):
            resumed.fetch_to_store(self.query)


if __name__ == "__main__":
    unittest.main()
