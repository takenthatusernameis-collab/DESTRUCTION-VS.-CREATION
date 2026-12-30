from pathlib import Path
import unittest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "gamma-ingestion.yml"


class GammaSnapshotWorkflowTests(unittest.TestCase):
    def _workflow_sections(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")
        audit_job_at = workflow.index("\n  audit:")
        return workflow, workflow[:audit_job_at], workflow[audit_job_at:]

    def test_restore_prefers_standalone_snapshot_but_keeps_legacy_cache_paths(self):
        workflow, ingest, _ = self._workflow_sections()
        restore_at = ingest.index("name: Restore latest durable Gamma checkpoint")
        copy_at = ingest.index("name: Verify and restore standalone Gamma snapshot")
        compile_at = ingest.index("name: Compile source")
        restore_step = ingest[restore_at:copy_at]
        copy_step = ingest[copy_at:compile_at]

        self.assertIn("runtime/polymarket-gamma.sqlite*", restore_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", restore_step)
        self.assertIn("actions/cache/restore@v4", restore_step)
        self.assertIn("if [ -f runtime/polymarket-gamma-snapshot.sqlite ] || [ -f runtime/polymarket-gamma-snapshot-manifest.json ]", copy_step)
        self.assertIn("--restore-existing", copy_step)
        self.assertIn("python -m paper_factory.gamma_snapshot", copy_step)
        self.assertIn("rm -f runtime/polymarket-gamma-snapshot.sqlite runtime/polymarket-gamma-snapshot-manifest.json", copy_step)

    def test_snapshot_is_created_after_scan_and_before_cache_and_artifact_export(self):
        workflow, ingest, _ = self._workflow_sections()
        scan_at = ingest.index("name: Resume complete public Gamma catalogue scan")
        snapshot_at = ingest.index("name: Create and verify standalone Gamma snapshot")
        cache_at = ingest.index("name: Save latest durable Gamma checkpoint")
        upload_at = ingest.index("name: Preserve SQLite checkpoints and completed report")
        self.assertLess(scan_at, snapshot_at)
        self.assertLess(snapshot_at, cache_at)
        self.assertLess(cache_at, upload_at)

        snapshot_step = ingest[snapshot_at:cache_at]
        self.assertIn("if: always()", snapshot_step)
        self.assertIn("python -m paper_factory.gamma_snapshot", snapshot_step)
        self.assertIn("--snapshot runtime/polymarket-gamma-snapshot.sqlite", snapshot_step)
        self.assertIn("--manifest runtime/polymarket-gamma-snapshot-manifest.json", snapshot_step)

        cache_step = ingest[cache_at:upload_at]
        self.assertIn("if: always()", cache_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", cache_step)
        self.assertIn("runtime/polymarket-gamma-snapshot-manifest.json", cache_step)
        self.assertNotIn("runtime/polymarket-gamma.sqlite*", cache_step)

        upload_step = ingest[upload_at:]
        self.assertIn("if: always()", upload_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", upload_step)
        self.assertIn("runtime/polymarket-gamma-snapshot-manifest.json", upload_step)
        self.assertIn("runtime/polymarket-gamma-report.json", upload_step)
        self.assertNotIn("runtime/polymarket-gamma.sqlite*", upload_step)

    def test_snapshot_cache_and_primary_artifact_phases_are_measured_and_flushed(self):
        workflow, ingest, _ = self._workflow_sections()
        self.assertIn("--telemetry runtime/polymarket-gamma-phase-telemetry.jsonl", workflow)
        self.assertIn("id: cache_save_timer", ingest)
        self.assertIn("id: cache_save", ingest)
        self.assertIn("Record cache-save telemetry", ingest)
        self.assertIn("id: artifact_upload_timer", ingest)
        self.assertIn("id: artifact_upload", ingest)
        self.assertIn("Record artifact-upload telemetry", ingest)
        self.assertIn("runtime/polymarket-gamma-phase-telemetry.jsonl", ingest)
        self.assertIn("steps.cache_save.outcome", ingest)
        self.assertIn("steps.artifact_upload.outcome", ingest)
        self.assertLess(ingest.index("Save latest durable Gamma checkpoint"), ingest.index("Record cache-save telemetry"))
        self.assertLess(ingest.index("Record cache-save telemetry"), ingest.index("Preserve SQLite checkpoints and completed report"))
        self.assertLess(ingest.index("Preserve SQLite checkpoints and completed report"), ingest.index("Record artifact-upload telemetry"))

    def test_primary_artifact_id_is_exposed_as_ingest_job_output(self):
        _, ingest, _ = self._workflow_sections()
        self.assertIn("primary_artifact_id: ${{ steps.artifact_upload.outputs.artifact-id }}", ingest)
        self.assertIn("id: artifact_upload", ingest)
        self.assertIn("name: polymarket-gamma-catalogue-${{ github.run_id }}-${{ github.run_attempt }}", ingest)
        self.assertNotIn("Independently audit standalone Gamma snapshot", ingest)

    def test_independent_audit_job_always_runs_and_uses_only_exact_primary_artifact(self):
        workflow, ingest, audit = self._workflow_sections()
        self.assertIn("name: Independent Gamma snapshot audit", audit)
        self.assertIn("needs: ingest", audit)
        self.assertIn("always()", audit)
        self.assertIn("needs.ingest.outputs.primary_artifact_id", audit)
        # No new custom audit timeout: preserve the existing 350/355-minute caps.
        self.assertNotIn("timeout-minutes:", audit)
        self.assertIn("actions/download-artifact@v6", audit)
        download = audit.split("name: Download preserved primary snapshot artifact", 1)[1].split("name: Independently audit preserved Gamma snapshot", 1)[0]
        self.assertIn("if: always()", download)
        self.assertIn("artifact-ids: ${{ needs.ingest.outputs.primary_artifact_id }}", download)
        self.assertIn("path: runtime/artifacts", download)
        audit_cli = audit.split("name: Independently audit preserved Gamma snapshot", 1)[1].split("name: Preserve independent Gamma audit report", 1)[0]
        self.assertIn("if: always()", audit_cli)
        self.assertIn("--database runtime/artifacts/polymarket-gamma-snapshot.sqlite", audit_cli)
        self.assertIn("--manifest runtime/artifacts/polymarket-gamma-snapshot-manifest.json", audit_cli)
        self.assertIn("--report runtime/polymarket-gamma-audit-report.json", audit_cli)
        self.assertIn("actions/upload-artifact@v6", audit)
        self.assertIn("name: polymarket-gamma-audit-${{ github.run_id }}-${{ github.run_attempt }}", audit)
        self.assertNotIn("gamma_cli", audit)
        self.assertNotIn("gamma-ingestion.yml", audit)
        self.assertNotIn("Independently audit standalone Gamma snapshot", ingest)

    def test_schedule_concurrency_permissions_and_existing_time_caps_remain_unchanged(self):
        workflow, _, _ = self._workflow_sections()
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
        task = (ROOT / "tasks" / "GAMMA-INDEPENDENT-AUDIT-JOB-2026-12-30.md").read_text(encoding="utf-8")
        self.assertIn("Workflow failure-preservation and audit independence", master)
        self.assertIn("NOT_ESTABLISHED", readme)
        self.assertIn("all eight", task.lower())
        self.assertIn("workflow dispatch/rerun/cancellation", task.lower())


if __name__ == "__main__":
    unittest.main()
