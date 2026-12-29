import json
import tempfile
import unittest
from unittest import mock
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

    def test_elapsed_uses_monotonic_clock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            with mock.patch(
                "paper_factory.gamma_telemetry.time.monotonic_ns",
                return_value=2_500_000_000,
            ):
                event = record_phase_event(
                    path, "cache_save", "complete",
                    started_at_ns=1_000_000_000, outcome="success",
                )
            self.assertEqual(event["elapsed_ms"], 1500.0)

    def test_short_append_rolls_back_partial_jsonl_record(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            record_phase_event(path, "cache_save", "start")
            original = path.read_bytes()
            real_write = os.write

            def partial_write(fd, data):
                return real_write(fd, data[: max(1, len(data) // 2)])

            with mock.patch("paper_factory.gamma_telemetry.os.write", side_effect=partial_write):
                with self.assertRaisesRegex(OSError, "short write"):
                    record_phase_event(path, "cache_save", "complete", outcome="success")
            self.assertEqual(path.read_bytes(), original)
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["event"], "start")


if __name__ == "__main__":
    unittest.main()
