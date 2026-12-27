from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "gamma-ingestion.yml"


class GammaWorkflowExportTests(unittest.TestCase):
    def test_summary_is_written_before_durable_cache_and_artifact_export(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        summary_at = workflow.index("name: Write durable checkpoint progress summary")
        cache_at = workflow.index("name: Save latest durable Gamma checkpoint")
        upload_at = workflow.index("name: Preserve SQLite checkpoints and completed report")

        self.assertLess(summary_at, cache_at)
        self.assertLess(cache_at, upload_at)

        summary_step = workflow[summary_at:cache_at]
        self.assertIn("if: always()", summary_step)
        self.assertIn("python -m paper_factory.gamma_cli", summary_step)
        self.assertIn("--progress-report runtime/polymarket-gamma-progress.json", summary_step)
        self.assertIn("--summary-only", summary_step)

        cache_step = workflow[cache_at:upload_at]
        self.assertIn("if: always()", cache_step)
        self.assertIn("runtime/polymarket-gamma.sqlite*", cache_step)
        self.assertIn("actions/cache/save@v4", cache_step)

        upload_step = workflow[upload_at:]
        self.assertIn("if: always()", upload_step)
        self.assertIn("runtime/polymarket-gamma.sqlite*", upload_step)
        self.assertIn("runtime/polymarket-gamma-report.json", upload_step)
        self.assertIn("runtime/polymarket-gamma-progress.json", upload_step)

    def test_authorized_execution_limits_remain_355_and_350_minutes(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("timeout-minutes: 355", workflow)
        self.assertIn("timeout-minutes: 350", workflow)


if __name__ == "__main__":
    unittest.main()
