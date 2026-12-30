import unittest

from paper_factory.gamma_workflow import (
    audit_job_should_run,
    summarize_gamma_workflow_outcome,
)


class GammaWorkflowOutcomeTests(unittest.TestCase):
    def test_scan_failure_does_not_suppress_audit_after_primary_upload(self):
        self.assertTrue(audit_job_should_run("artifact-123", "failure"))
        result = summarize_gamma_workflow_outcome(
            ingest_result="failure",
            primary_artifact_id="artifact-123",
            audit_job_result="success",
            audit_report={"accepted": True},
            audit_report_exists=True,
            audit_report_upload_result="success",
        )
        self.assertTrue(result["primary_artifact_preserved"])
        self.assertEqual(result["audit_job_result"], "success")
        self.assertEqual(result["catalogue_acceptance"], "VERIFIED")

    def test_audit_failure_does_not_erase_primary_artifact_evidence(self):
        result = summarize_gamma_workflow_outcome(
            ingest_result="failure",
            primary_artifact_id="artifact-123",
            audit_job_result="failure",
            audit_report=None,
            audit_report_exists=False,
            audit_report_upload_result="success",
        )
        self.assertTrue(result["primary_artifact_preserved"])
        self.assertEqual(result["audit_job_result"], "failure")
        self.assertFalse(result["audit_report_persisted"])
        self.assertEqual(result["catalogue_acceptance"], "NOT_ESTABLISHED")

    def test_audit_report_upload_failure_blocks_durable_acceptance_claim(self):
        result = summarize_gamma_workflow_outcome(
            ingest_result="success",
            primary_artifact_id="artifact-123",
            audit_job_result="success",
            audit_report={"accepted": True},
            audit_report_exists=True,
            audit_report_upload_result="failure",
        )
        self.assertTrue(result["audit_report_accepted"])
        self.assertFalse(result["audit_report_persisted"])
        self.assertEqual(result["catalogue_acceptance"], "NOT_ESTABLISHED")

    def test_cancellation_after_primary_preservation_keeps_audit_eligible(self):
        self.assertTrue(audit_job_should_run("artifact-123", "cancelled"))
        result = summarize_gamma_workflow_outcome(
            ingest_result="cancelled",
            primary_artifact_id="artifact-123",
            audit_job_result="success",
            audit_report={"accepted": True},
            audit_report_exists=True,
            audit_report_upload_result="success",
        )
        self.assertTrue(result["primary_artifact_preserved"])
        self.assertEqual(result["catalogue_acceptance"], "VERIFIED")

    def test_audit_job_cancellation_does_not_erase_primary_artifact_evidence(self):
        result = summarize_gamma_workflow_outcome(
            ingest_result="failure",
            primary_artifact_id="artifact-123",
            audit_job_result="cancelled",
            audit_report=None,
            audit_report_exists=False,
            audit_report_upload_result="not_run",
        )
        self.assertTrue(result["primary_artifact_preserved"])
        self.assertEqual(result["audit_job_result"], "cancelled")
        self.assertFalse(result["audit_report_persisted"])
        self.assertEqual(result["catalogue_acceptance"], "NOT_ESTABLISHED")

    def test_missing_primary_artifact_prevents_audit_and_acceptance(self):
        self.assertFalse(audit_job_should_run(None, "failure"))
        result = summarize_gamma_workflow_outcome(
            ingest_result="failure",
            primary_artifact_id=None,
            audit_job_result="skipped",
            audit_report=None,
            audit_report_exists=False,
            audit_report_upload_result="not_run",
        )
        self.assertFalse(result["audit_job_eligible"])
        self.assertEqual(result["audit_job_result"], "not_run")
        self.assertEqual(result["catalogue_acceptance"], "NOT_ESTABLISHED")

    def test_invalid_workflow_outcome_is_rejected(self):
        with self.assertRaises(ValueError):
            audit_job_should_run("artifact-123", "unknown")


if __name__ == "__main__":
    unittest.main()
