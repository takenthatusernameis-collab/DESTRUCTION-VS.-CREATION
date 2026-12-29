import json
import tempfile
import unittest
from pathlib import Path

from paper_factory.gamma_telemetry import record_phase_event


class GammaTelemetryTests(unittest.TestCase):
    def test_events_are_bounded_jsonl_records_with_durable_elapsed_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "runtime" / "phases.jsonl"
            started = 1
            first = record_phase_event(path, "cache_save", "start")
            second = record_phase_event(
                path, "cache_save", "failure",
                started_at_ns=started, outcome="cancelled", detail="bounded detail",
            )
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[0]["event"], "start")
            self.assertEqual(rows[1]["event"], "failure")
            self.assertEqual(rows[1]["outcome"], "cancelled")
            self.assertGreaterEqual(rows[1]["elapsed_ms"], 0)
            self.assertLessEqual(len(rows[1]["detail"]), 240)
            self.assertTrue(rows[0]["timestamp_utc"].endswith("+00:00"))

    def test_unknown_phase_and_event_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            with self.assertRaises(ValueError):
                record_phase_event(path, "raw_cursor", "start")
            with self.assertRaises(ValueError):
                record_phase_event(path, "cache_save", "secret")
            self.assertFalse(path.exists())


if __name__ == "__main__":
    unittest.main()
