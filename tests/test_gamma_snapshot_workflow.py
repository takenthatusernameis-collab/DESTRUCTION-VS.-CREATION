from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "gamma-ingestion.yml"


class GammaSnapshotWorkflowTests(unittest.TestCase):
    def test_restore_prefers_standalone_snapshot_but_keeps_legacy_cache_paths(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        restore_at = workflow.index("name: Restore latest durable Gamma checkpoint")
        copy_at = workflow.index("name: Verify and restore standalone Gamma snapshot")
        compile_at = workflow.index("name: Compile source")
        restore_step = workflow[restore_at:copy_at]
        copy_step = workflow[copy_at:compile_at]

        self.assertIn("runtime/polymarket-gamma.sqlite*", restore_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", restore_step)
        self.assertIn("actions/cache/restore@v4", restore_step)
        self.assertIn("if [ -f runtime/polymarket-gamma-snapshot.sqlite ] || [ -f runtime/polymarket-gamma-snapshot-manifest.json ]", copy_step)
        self.assertIn("--restore-existing", copy_step)
        self.assertIn("python -m paper_factory.gamma_snapshot", copy_step)
        self.assertIn("rm -f runtime/polymarket-gamma-snapshot.sqlite runtime/polymarket-gamma-snapshot-manifest.json", copy_step)

    def test_snapshot_is_created_after_scan_and_before_cache_and_artifact_export(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        scan_at = workflow.index("name: Resume complete public Gamma catalogue scan")
        snapshot_at = workflow.index("name: Create and verify standalone Gamma snapshot")
        cache_at = workflow.index("name: Save latest durable Gamma checkpoint")
        upload_at = workflow.index("name: Preserve SQLite checkpoints and completed report")
        self.assertLess(scan_at, snapshot_at)
        self.assertLess(snapshot_at, cache_at)
        self.assertLess(cache_at, upload_at)

        snapshot_step = workflow[snapshot_at:cache_at]
        self.assertIn("if: always()", snapshot_step)
        self.assertIn("python -m paper_factory.gamma_snapshot", snapshot_step)
        self.assertIn("--snapshot runtime/polymarket-gamma-snapshot.sqlite", snapshot_step)
        self.assertIn("--manifest runtime/polymarket-gamma-snapshot-manifest.json", snapshot_step)

        cache_step = workflow[cache_at:upload_at]
        self.assertIn("if: always()", cache_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", cache_step)
        self.assertIn("runtime/polymarket-gamma-snapshot-manifest.json", cache_step)
        self.assertNotIn("runtime/polymarket-gamma.sqlite*", cache_step)

        upload_step = workflow[upload_at:]
        self.assertIn("if: always()", upload_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", upload_step)
        self.assertIn("runtime/polymarket-gamma-snapshot-manifest.json", upload_step)
        self.assertIn("runtime/polymarket-gamma-report.json", upload_step)
        self.assertNotIn("runtime/polymarket-gamma.sqlite*", upload_step)

    def test_snapshot_cache_and_artifact_phases_are_measured_and_flushed(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("--telemetry runtime/polymarket-gamma-phase-telemetry.jsonl", workflow)
        self.assertIn("id: cache_save_timer", workflow)
        self.assertIn("id: cache_save", workflow)
        self.assertIn("Record cache-save telemetry", workflow)
        self.assertIn("id: artifact_upload_timer", workflow)
        self.assertIn("id: artifact_upload", workflow)
        self.assertIn("Record artifact-upload telemetry", workflow)
        self.assertIn("runtime/polymarket-gamma-phase-telemetry.jsonl", workflow)
        self.assertIn("steps.cache_save.outcome", workflow)
        self.assertIn("steps.artifact_upload.outcome", workflow)
        self.assertIn("name: Independently audit standalone Gamma snapshot", workflow)
        self.assertIn("python -m paper_factory.gamma_audit", workflow)
        self.assertIn("name: Preserve independent Gamma audit report", workflow)
        self.assertIn("runtime/polymarket-gamma-audit-report.json", workflow)
        primary_at = workflow.index("name: Preserve SQLite checkpoints and completed report")
        audit_at = workflow.index("name: Independently audit standalone Gamma snapshot")
        audit_upload_at = workflow.index("name: Preserve independent Gamma audit report")
        primary_step = workflow[primary_at:audit_at]
        audit_step = workflow[audit_at:audit_upload_at]
        audit_upload_step = workflow[audit_upload_at:]
        self.assertIn("if: always()", primary_step)
        self.assertIn("if: always()", audit_step)
        self.assertIn("if: always()", audit_upload_step)
        self.assertIn("name: polymarket-gamma-catalogue-", primary_step)
        self.assertIn("name: polymarket-gamma-audit-", audit_upload_step)
        self.assertNotIn("runtime/polymarket-gamma-audit-report.json", primary_step)
        self.assertLess(primary_at, audit_at)
        self.assertLess(workflow.index("Save latest durable Gamma checkpoint"), workflow.index("Record cache-save telemetry"))
        self.assertLess(workflow.index("Record cache-save telemetry"), workflow.index("Preserve SQLite checkpoints and completed report"))
        self.assertLess(workflow.index("Preserve SQLite checkpoints and completed report"), workflow.index("Record artifact-upload telemetry"))

    def test_schedule_concurrency_permissions_and_time_caps_remain_unchanged(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn('cron: "17 3 * * *"', workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("group: polymarket-gamma-ingestion", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("timeout-minutes: 355", workflow)
        self.assertIn("timeout-minutes: 350", workflow)
        self.assertIn("max_response_bytes", Path(ROOT / "paper_factory" / "gamma_cli.py").read_text(encoding="utf-8"))

    def test_operational_handoff_documents_keep_acceptance_and_safety_gates_explicit(self):
        master = (ROOT / "MASTER_PROMPT.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        task = (ROOT / "tasks" / "GAMMA-TRANSPORT-RESET-AND-CANONICAL-PR-INTEGRATION-2026-12-29.md").read_text(encoding="utf-8")
        self.assertIn("Workflow failure-preservation and audit independence", master)
        self.assertIn("NOT_ESTABLISHED", readme)
        self.assertIn("all eight", task.lower())
        self.assertIn("no dispatch", task.lower())


if __name__ == "__main__":
    unittest.main()
