"""Deterministic policy for preserving Gamma audit outcomes across jobs.

This module models workflow decisions independently of GitHub's runner service.
It does not claim to emulate GitHub Actions scheduling or artifact transport.
"""
from __future__ import annotations

from typing import Any


_INGEST_RESULTS = {"success", "failure", "cancelled", "skipped"}
_AUDIT_RESULTS = {"success", "failure", "cancelled", "skipped"}
_UPLOAD_RESULTS = {"success", "failure", "cancelled", "skipped", "not_run"}


def audit_job_should_run(primary_artifact_id: str | None, ingest_result: str) -> bool:
    """Run audit whenever the primary artifact was preserved, regardless of scan result."""
    if ingest_result not in _INGEST_RESULTS:
        raise ValueError(f"unsupported ingest result: {ingest_result!r}")
    return isinstance(primary_artifact_id, str) and bool(primary_artifact_id.strip())


def summarize_gamma_workflow_outcome(
    *,
    ingest_result: str,
    primary_artifact_id: str | None,
    audit_job_result: str,
    audit_report: dict[str, Any] | None,
    audit_report_exists: bool,
    audit_report_upload_result: str,
) -> dict[str, Any]:
    """Keep scan, primary-artifact, audit, and audit-report persistence outcomes separate."""
    eligible = audit_job_should_run(primary_artifact_id, ingest_result)
    if audit_job_result not in _AUDIT_RESULTS:
        raise ValueError(f"unsupported audit result: {audit_job_result!r}")
    if audit_report_upload_result not in _UPLOAD_RESULTS:
        raise ValueError(
            f"unsupported audit report upload result: {audit_report_upload_result!r}"
        )

    report_accepted = (
        isinstance(audit_report, dict) and audit_report.get("accepted") is True
    )
    report_persisted = (
        eligible
        and audit_report_exists
        and audit_report_upload_result == "success"
    )
    catalogue_accepted = (
        eligible
        and audit_job_result == "success"
        and report_accepted
        and report_persisted
    )
    return {
        "ingest_result": ingest_result,
        "primary_artifact_preserved": eligible,
        "primary_artifact_id": primary_artifact_id if eligible else None,
        "audit_job_eligible": eligible,
        "audit_job_result": audit_job_result if eligible else "not_run",
        "audit_report_accepted": report_accepted,
        "audit_report_persisted": report_persisted,
        "catalogue_acceptance": "VERIFIED" if catalogue_accepted else "NOT_ESTABLISHED",
    }
