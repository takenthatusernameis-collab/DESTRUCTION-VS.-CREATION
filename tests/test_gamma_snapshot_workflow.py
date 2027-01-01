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
        _, ingest, _ = self._workflow_sections()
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

        artifact_paths_at = ingest.index("name: Select durable SQLite artifact inputs")
        cache_step = ingest[cache_at:artifact_paths_at]
        self.assertIn("if: always()", cache_step)
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", cache_step)
        self.assertIn("runtime/polymarket-gamma-snapshot-manifest.json", cache_step)
        self.assertNotIn("runtime/polymarket-gamma.sqlite*", cache_step)

        artifact_paths_step = ingest[artifact_paths_at:upload_at]
        for path in (
            "runtime/polymarket-gamma-snapshot.sqlite",
            "runtime/polymarket-gamma-snapshot-manifest.json",
            "runtime/polymarket-gamma-report.json",
            "runtime/polymarket-gamma-progress.json",
            "runtime/polymarket-gamma-phase-telemetry.jsonl",
            "runtime/polymarket-gamma.sqlite*",
        ):
            self.assertIn(path, artifact_paths_step)

        upload_step = ingest[upload_at:]
        self.assertIn("if: always()", upload_step)
        self.assertIn("steps.artifact_paths.outputs.paths", upload_step)
        self.assertNotIn("runtime/polymarket-gamma.sqlite*", upload_step)
        self.assertNotIn("gamma_audit", upload_step)

    def test_snapshot_cache_and_artifact_phases_are_measured_and_flushed(self):
        workflow, ingest, audit = self._workflow_sections()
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
        cache_telemetry_at = ingest.index("name: Record cache-save telemetry")
        artifact_timer_at = ingest.index("name: Start artifact-upload telemetry")
        cache_telemetry = ingest[cache_telemetry_at:artifact_timer_at]
        self.assertIn("missing_snapshot_or_manifest", cache_telemetry)
        self.assertIn("EVENT=failure", cache_telemetry)

        primary_at = ingest.index("name: Preserve SQLite checkpoints and completed report")
        primary_end = ingest.index("name: Record artifact-upload telemetry")
        primary_step = ingest[primary_at:primary_end]
        self.assertIn("if: always()", primary_step)
        self.assertIn("name: polymarket-gamma-catalogue-", primary_step)
        self.assertNotIn("runtime/polymarket-gamma-audit-report.json", primary_step)
        self.assertLess(primary_at, primary_end)

        self.assertIn("name: Independently audit standalone Gamma snapshot", audit)
        self.assertIn("python -m paper_factory.gamma_audit", audit)
        self.assertIn("name: Preserve independent Gamma audit report", audit)
        self.assertIn("runtime/polymarket-gamma-audit-report.json", audit)
        self.assertIn("if: always()", audit)
        self.assertIn("name: polymarket-gamma-audit-", audit)
        self.assertLess(audit.index("Download immutable primary Gamma artifact"), audit.index("Independently audit standalone Gamma snapshot"))
        self.assertLess(audit.index("Independently audit standalone Gamma snapshot"), audit.index("Preserve independent Gamma audit report"))

    def test_audit_runs_in_separate_bounded_job_and_survives_ingest_failure(self):
        _, ingest, audit = self._workflow_sections()
        self.assertIn("needs: ingest", audit)
        self.assertIn("if: always()", audit)
        # The independent audit has its own bounded runner budget; the
        # existing ingestion and scan caps remain 355 and 350 minutes.
        self.assertNotIn("timeout-minutes:", audit)
        self.assertIn("actions/download-artifact@v6", audit)
        self.assertRegex(
            ingest,
            r"(?m)^\s+primary_artifact_id:\s*\$\{\{\s*steps\.artifact_upload\.outputs\.artifact-id\s*\}\}\s*$",
        )
        self.assertIn("artifact-ids: ${{ needs.ingest.outputs.primary_artifact_id }}", audit)
        download_at = audit.index("name: Download immutable primary Gamma artifact")
        recovery_at = audit.index("name: Recover standalone snapshot from preserved source database when needed")
        download_step = audit[download_at:recovery_at]
        # Only the primary input must be pinned by immutable artifact ID. The
        # later audit-report artifact may legitimately include run_attempt.
        self.assertNotRegex(download_step, r"(?m)^\s*name:.*github\.run_attempt")
        self.assertIn("path: runtime/audit-input", audit)
        self.assertIn("name: Recover standalone snapshot from preserved source database when needed", audit)
        recovery_at = audit.index("Recover standalone snapshot from preserved source database")
        audit_at = audit.index("Independently audit standalone Gamma snapshot")
        self.assertLess(audit.index("Download immutable primary Gamma artifact"), recovery_at)
        self.assertLess(recovery_at, audit_at)
        recovery_step = audit[recovery_at:audit_at]
        self.assertIn("runtime/audit-input/polymarket-gamma.sqlite", recovery_step)
        self.assertIn("python -m paper_factory.gamma_snapshot", recovery_step)
        self.assertIn("--snapshot runtime/audit-input/polymarket-gamma-snapshot.sqlite", recovery_step)
        self.assertIn("--manifest runtime/audit-input/polymarket-gamma-snapshot-manifest.json", recovery_step)
        self.assertIn("--database runtime/audit-input/polymarket-gamma-snapshot.sqlite", audit)
        self.assertIn("--manifest runtime/audit-input/polymarket-gamma-snapshot-manifest.json", audit)
        self.assertIn("if: always()", audit[audit.index("Preserve independent Gamma audit report"):])
        self.assertNotIn("gamma_audit", ingest)

    def test_source_database_fallback_is_conditionally_uploaded_and_recovered_on_audit_runner(self):
        workflow, ingest, audit = self._workflow_sections()
        stage_at = ingest.index("name: Select durable SQLite artifact inputs")
        timer_at = ingest.index("name: Preserve SQLite checkpoints and completed report")
        stage = ingest[stage_at:timer_at]
        self.assertIn("if [ ! -s runtime/polymarket-gamma-snapshot.sqlite ]", stage)
        self.assertIn("|| [ ! -s runtime/polymarket-gamma-snapshot-manifest.json ]", stage)
        self.assertIn('echo "runtime/polymarket-gamma.sqlite*"', stage)
        self.assertIn('id: artifact_paths', stage)
        self.assertIn("GITHUB_OUTPUT", stage)
        self.assertIn("runtime/polymarket-gamma.sqlite*", ingest)

        download_at = audit.index("name: Download immutable primary Gamma artifact")
        recover_at = audit.index("name: Recover standalone snapshot from preserved source database when needed")
        audit_at = audit.index("name: Independently audit standalone Gamma snapshot")
        self.assertLess(download_at, recover_at)
        self.assertLess(recover_at, audit_at)
        recovery = audit[recover_at:audit_at]
        self.assertIn("runtime/audit-input/polymarket-gamma.sqlite", recovery)
        self.assertIn("python -m paper_factory.gamma_snapshot", recovery)
        self.assertIn("else", recovery)
        self.assertIn("neither a standalone snapshot/manifest nor a source SQLite fallback", recovery)

    def test_progress_summary_runs_before_cache_and_primary_artifact_export(self):
        _, ingest, _ = self._workflow_sections()
        summary_at = ingest.index("name: Write durable checkpoint progress summary")
        cache_at = ingest.index("name: Save latest durable Gamma checkpoint")
        upload_at = ingest.index("name: Preserve SQLite checkpoints and completed report")
        self.assertLess(summary_at, cache_at)
        self.assertLess(cache_at, upload_at)

        summary_step = ingest[summary_at:cache_at]
        self.assertIn("if: always()", summary_step)
        self.assertIn("python -m paper_factory.gamma_cli", summary_step)
        self.assertIn("--progress-report runtime/polymarket-gamma-progress.json", summary_step)
        self.assertIn("--summary-only", summary_step)

        upload_step = ingest[upload_at:]
        self.assertIn("runtime/polymarket-gamma-progress.json", ingest)

    def test_schedule_concurrency_permissions_and_existing_time_caps_remain_unchanged(self):
        workflow, _, audit = self._workflow_sections()
        self.assertIn('cron: "17 3 * * *"', workflow)
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertIn("group: polymarket-gamma-ingestion", workflow)
        self.assertIn("cancel-in-progress: false", workflow)
        self.assertIn("timeout-minutes: 355", workflow)
        self.assertIn("timeout-minutes: 350", workflow)
        self.assertEqual(audit.count("timeout-minutes:"), 0)
        self.assertIn("max_response_bytes", Path(ROOT / "paper_factory" / "gamma_cli.py").read_text(encoding="utf-8"))

    def test_operational_handoff_documents_keep_acceptance_and_safety_gates_explicit(self):
        master = (ROOT / "MASTER_PROMPT.md").read_text(encoding="utf-8")
        domain_spec = (ROOT / "prompt.md").read_text(encoding="utf-8")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        task = (ROOT / "tasks" / "GAMMA-TRANSPORT-RESET-AND-CANONICAL-PR-INTEGRATION-2026-12-29.md").read_text(encoding="utf-8")
        self.assertIn("prompt.md", master)
        self.assertIn("Autonomy and human-intervention minimization", master)
        self.assertIn("Ask the user only when", master)
        self.assertIn("Anti-slop and materiality gate", master)
        self.assertIn("Commit only coherent, verified", master)
        self.assertIn("Workflow failure-preservation and audit independence", domain_spec)
        self.assertIn("Gamma catalogue acceptance", domain_spec)
        self.assertIn("Commit discipline and execution response", domain_spec)
        self.assertNotIn("Universal pre-response rule", domain_spec)
        self.assertNotIn("Current inherited next task", domain_spec)
        self.assertIn("NOT_ESTABLISHED", readme)
        self.assertIn("all eight", task.lower())
        self.assertIn("no dispatch", task.lower())


    def test_audit_fails_closed_when_primary_artifact_id_is_missing(self):
        _, _, audit = self._workflow_sections()
        preflight_at = audit.index("name: Require immutable primary Gamma artifact ID")
        download_at = audit.index("name: Download immutable primary Gamma artifact")
        recovery_at = audit.index("name: Recover standalone snapshot from preserved source database when needed")
        audit_at = audit.index("name: Independently audit standalone Gamma snapshot")
        report_at = audit.index("name: Preserve independent Gamma audit report")

        preflight = audit[preflight_at:download_at]
        self.assertIn('PRIMARY_ARTIFACT_ID: ${{ needs.ingest.outputs.primary_artifact_id }}', preflight)
        self.assertIn('echo "available=false" >> "$GITHUB_OUTPUT"', preflight)
        self.assertIn('"primary_artifact_id_missing:', preflight)
        self.assertIn("refusing an unpinned artifact download", preflight)
        self.assertIn('echo "available=true" >> "$GITHUB_OUTPUT"', preflight)

        gate = "if: ${{ always() && steps.primary_artifact_preflight.outputs.available == 'true' }}"
        self.assertIn(gate, audit[download_at:recovery_at])
        self.assertIn(gate, audit[recovery_at:audit_at])
        self.assertIn(gate, audit[audit_at:report_at])
        self.assertIn("if: always()", audit[report_at:])
        self.assertIn("runtime/polymarket-gamma-audit-report.json", audit[report_at:])


if __name__ == "__main__":
    unittest.main()
