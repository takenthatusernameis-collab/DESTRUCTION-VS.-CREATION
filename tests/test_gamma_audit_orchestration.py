import hashlib
import unittest

from paper_factory.gamma_audit_orchestration import (
    AuditJobCancelled,
    AuditReport,
    PrimaryArtifact,
    execute_gamma_audit_job,
)


def primary_artifact():
    return PrimaryArtifact(
        run_id=123,
        run_attempt=1,
        name="polymarket-gamma-catalogue-123-1",
        sha256="a" * 64,
        size_bytes=4096,
    )


class GammaAuditOrchestrationTests(unittest.TestCase):
    def test_scan_failure_does_not_prevent_audit_after_primary_artifact_is_preserved(self):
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
        self.assertEqual(result.audit_status, "success")
        self.assertTrue(result.audit_accepted)
        self.assertEqual(result.report_upload_status, "success")
        self.assertEqual(result.report_sha256, hashlib.sha256(uploaded[0]).hexdigest())

    def test_report_upload_failure_does_not_change_primary_artifact_or_audit_outcome(self):
        artifact = primary_artifact()
        report = AuditReport(b'{"accepted":false}', accepted=False)

        def fail_upload(_content):
            raise OSError("injected report upload failure")

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=lambda receipt: report,
            upload_report=fail_upload,
        )

        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "success")
        self.assertFalse(result.audit_accepted)
        self.assertEqual(result.report_upload_status, "failure")
        self.assertIn("injected report upload failure", result.report_upload_error)
        self.assertEqual(result.report_sha256, hashlib.sha256(report.content).hexdigest())

    def test_audit_exception_preserves_primary_and_skips_report_upload(self):
        artifact = primary_artifact()

        def fail_audit(_receipt):
            raise RuntimeError("injected audit failure")

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=fail_audit,
            upload_report=lambda _content: self.fail("report upload must not run"),
        )

        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "failure")
        self.assertIsNone(result.audit_accepted)
        self.assertEqual(result.report_upload_status, "not_attempted")
        self.assertIn("injected audit failure", result.audit_error)

    def test_cancellation_after_primary_preservation_keeps_primary_outcome_separate(self):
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
        self.assertIsNone(result.audit_accepted)
        self.assertEqual(result.report_upload_status, "not_attempted")
        self.assertIn("injected runner cancellation", result.audit_error)

    def test_missing_primary_artifact_still_runs_audit_and_can_upload_failure_report(self):
        uploaded = []
        observed = []

        def audit(receipt):
            observed.append(receipt)
            return AuditReport(b'{"accepted":false,"error":"missing artifact"}', accepted=False)

        result = execute_gamma_audit_job(
            scan_conclusion="cancelled",
            primary_artifact=None,
            audit=audit,
            upload_report=uploaded.append,
        )

        self.assertEqual(observed, [None])
        self.assertEqual(len(uploaded), 1)
        self.assertFalse(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "success")
        self.assertFalse(result.audit_accepted)
        self.assertEqual(result.report_upload_status, "success")

    def test_invalid_audit_callback_result_preserves_primary_and_skips_upload(self):
        artifact = primary_artifact()

        result = execute_gamma_audit_job(
            scan_conclusion="failure",
            primary_artifact=artifact,
            audit=lambda _receipt: {"accepted": True},
            upload_report=lambda _content: self.fail("report upload must not run"),
        )

        self.assertTrue(result.primary_artifact_preserved)
        self.assertEqual(result.audit_status, "failure")
        self.assertIsNone(result.audit_accepted)
        self.assertEqual(result.report_upload_status, "not_attempted")
        self.assertIn("audit callback must return AuditReport", result.audit_error)

    def test_primary_artifact_receipt_rejects_malformed_digest(self):
        with self.assertRaises(ValueError):
            PrimaryArtifact(
                run_id=123,
                run_attempt=1,
                name="catalogue",
                sha256="not-a-digest",
                size_bytes=1,
            )

    def test_primary_artifact_receipt_rejects_malformed_metadata(self):
        valid = {
            "run_id": 123,
            "run_attempt": 1,
            "name": "polymarket-gamma-catalogue-123-1",
            "sha256": "a" * 64,
            "size_bytes": 4096,
        }
        invalid_fields = [
            ("boolean run_id", {"run_id": True}),
            ("zero run_id", {"run_id": 0}),
            ("boolean run_attempt", {"run_attempt": True}),
            ("blank artifact name", {"name": "  "}),
            ("uppercase SHA-256", {"sha256": "A" * 64}),
            ("boolean size", {"size_bytes": True}),
            ("negative size", {"size_bytes": -1}),
        ]
        for label, change in invalid_fields:
            with self.subTest(label=label):
                payload = {**valid, **change}
                with self.assertRaises((TypeError, ValueError)):
                    PrimaryArtifact(**payload)

    def test_invalid_scan_conclusion_is_rejected(self):
        with self.assertRaises(ValueError):
            execute_gamma_audit_job(
                scan_conclusion="unknown",
                primary_artifact=None,
                audit=lambda _receipt: AuditReport(b"{}", accepted=False),
                upload_report=lambda _content: None,
            )


if __name__ == "__main__":
    unittest.main()
