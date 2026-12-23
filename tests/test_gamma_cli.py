import json
import tempfile
import unittest
from pathlib import Path

from paper_factory.gamma_cli import run_and_write_report, write_report_atomic


class FakeCatalogue:
    def to_dict(self):
        return {
            "complete": True,
            "partitions": [{"complete": True} for _ in range(8)],
            "raw_page_hash_count": 8,
        }


class FakeStore:
    def __init__(self, path):
        self.database_path = Path(path)


class GammaCliTests(unittest.TestCase):
    def test_atomic_report_replaces_existing_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "report.json"
            path.parent.mkdir()
            path.write_text('{"old": true}\n', encoding="utf-8")
            write_report_atomic(path, {"complete": True, "count": 8})
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"complete": True, "count": 8},
            )
            self.assertEqual(
                [item.name for item in path.parent.iterdir()], ["report.json"]
            )

    def test_run_writes_report_only_after_catalogue_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "catalogue.sqlite"
            report = Path(tmp) / "report.json"
            calls = []

            def factory():
                calls.append(True)
                return object()

            # Exercise the report boundary without network access or a real DB.
            import paper_factory.gamma_cli as cli
            original_store = cli.GammaDiscoveryStore
            original_runner = cli.run_gamma_catalogue
            try:
                cli.GammaDiscoveryStore = lambda path: FakeStore(path)
                cli.run_gamma_catalogue = lambda adapter_factory, store: FakeCatalogue()
                payload = run_and_write_report(factory, database, report)
            finally:
                cli.GammaDiscoveryStore = original_store
                cli.run_gamma_catalogue = original_runner

            self.assertTrue(payload["report"]["complete"])
            self.assertTrue(report.exists())
            self.assertEqual(json.loads(report.read_text())["access"], "public-read-only")


if __name__ == "__main__":
    unittest.main()
