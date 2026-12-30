import hashlib
import unittest

from paper_factory.gamma_workflow import (
    AuditJobCancelled,
    AuditReport,
    PrimaryArtifact,
    audit_job_should_run,
    execute_gamma_audit_job,
)


def primary_artifact():
    return PrimaryArtifact(
        artifact_id="artifact-123",
        run_id=123,
        run_attempt=1,
        name="polymarket-gamma-catalogue-123-1",
        sha256="a" * 64,
        size_bytes=4096,
    )


class GammaWorkflowOutcomeTests(unittest.TestCase):
    def test_scan_failure_does_not_prevent_audit_after_primary_upload(self):
        artifact = primary_artifact()
        uploaded = []
        audited = []

        def audit(receipt):
            audited.append(receipt)
            self.assertIs(receipt, artifact)
            return AuditReport(b'{"accepted":true}', accepted=True)

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=audit,
            upload_report=uploaded.append,
        )

        self.assertEqual(audited, [artifact])
        self.assertEqual(uploaded, [b'{"accepted":true}'])
        self.assertEqual(result.scan_conclusion, "failure")
        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "accepted")
        self.assertEqual(result.report_upload_status, "success")
        self.assertEqual(result.report_sha256, hashlib.sha256(uploaded[0]).hexdigest())

    def test_audit_failure_does_not_erase_primary_artifact_evidence(self):
        artifact = primary_artifact()

        def fail_audit(_receipt):
            raise OSError("injected audit failure")

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=fail_audit,
            upload_report=lambda _content: self.fail("report upload must not run"),
        )

        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "failure")
        self.assertEqual(result.report_upload_status, "not_attempted")
        self.assertIn("injected audit failure", result.audit_error)

    def test_report_upload_failure_does_not_change_primary_or_audit_outcome(self):
        artifact = primary_artifact()
        report = AuditReport(b'{"accepted":true}', accepted=True)

        def fail_upload(_content):
            raise OSError("injected report upload failure")

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=lambda receipt: report,
            upload_report=fail_upload,
        )

        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "accepted")
        self.assertEqual(result.report_upload_status, "failure")
        self.assertIn("injected report upload failure", result.report_upload_error)
        self.assertEqual(result.report_sha256, hashlib.sha256(report.content).hexdigest())

    def test_runner_cancellation_after_primary_preservation_keeps_primary_outcome(self):
        artifact = primary_artifact()

        def cancel(_receipt):
            raise AuditJobCancelled("injected runner cancellation")

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=cancel,
            upload_report=lambda _content: self.fail("report upload must not run"),
        )

        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "cancelled")
        self.assertEqual(result.report_upload_status, "not_attempted")
        self.assertIn("injected runner cancellation", result.audit_error)

    def test_audit_rejection_is_not_misclassified_as_audit_execution_failure(self):
        artifact = primary_artifact()
        report = AuditReport(b'{"accepted":false}', accepted=False)
        result = execute_gamma_audit_job(
            scan_conclusion="success",
            primary_artifact=artifact,
            audit=lambda receipt: report,
            upload_report=lambda _content: None,
        )
        self.assertEqual(result.audit_status, "rejected")
        self.assertEqual(result.report_upload_status, "success")

    def test_exact_primary_artifact_gate_allows_scan_failure_but_requires_upload(self):
        self.assertTrue(audit_job_should_run("artifact-123", "failure"))
        self.assertTrue(audit_job_should_run("artifact-123", "cancelled"))
        self.assertFalse(audit_job_should_run(None, "failure"))
        self.assertFalse(audit_job_should_run("", "success"))

    def test_primary_artifact_receipt_rejects_malformed_digest(self):
        with self.assertRaises(ValueError):
            PrimaryArtifact(
                artifact_id="artifact-123",
                run_id=123,
                run_attempt=1,
                name="catalogue",
                sha256="not-a-digest",
                size_bytes=1,
            )

    def test_invalid_scan_conclusion_is_rejected(self):
        with self.assertRaises(ValueError):
            audit_job_should_run("artifact-123", "unknown")


if __name__ == "__main__":
    unittest.main()
