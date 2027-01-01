"""Regression tests for the Gamma ingestion/audit workflow contract."""
from __future__ import annotations

import re
import unittest
from pathlib import Path


WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "gamma-ingestion.yml"


class GammaWorkflowContractTests(unittest.TestCase):
    def test_audit_job_downloads_the_exact_primary_artifact_on_retry(self):
        workflow = WORKFLOW.read_text(encoding="utf-8")

        self.assertRegex(
            workflow,
            re.compile(
                r"(?m)^\s+primary_artifact_id:\s*"
                r"\$\{\{\s*steps\.artifact_upload\.outputs\.artifact-id\s*\}\}\s*$"
            ),
        )

        audit_start = workflow.index("\n  audit:")
        audit = workflow[audit_start:]
        download_start = audit.index("- name: Download immutable primary Gamma artifact")
        next_step = audit.find("\n      - name:", download_start + 1)
        download_step = audit[download_start:] if next_step < 0 else audit[download_start:next_step]
        with_start = download_step.index("\n        with:")
        download_inputs = download_step[with_start:]

        self.assertIn(
            "artifact-ids: ${{ needs.ingest.outputs.primary_artifact_id }}",
            download_inputs,
        )
        self.assertNotRegex(
            download_inputs,
            r"(?m)^\s*name:.*github\.run_attempt",
        )
        self.assertIn("needs: ingest", audit)


if __name__ == "__main__":
    unittest.main()
