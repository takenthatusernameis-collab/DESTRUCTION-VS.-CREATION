"""Deterministic orchestration boundary for the separate Gamma audit job.

This module models the job-level contract independently of GitHub Actions:
the primary artifact must be preserved before the downstream audit starts;
the audit consumes its immutable receipt; and audit/report failures or
cancellation must not rewrite the primary-artifact outcome.

It is a local, injectable orchestration boundary. Tests using it are not claims
that a real GitHub-hosted runner cancellation or artifact-service failure was
executed.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class PrimaryArtifact:
    """Immutable receipt for an artifact preserved by the ingest job."""

    run_id: int
    run_attempt: int
    name: str
    sha256: str
    size_bytes: int

    def __post_init__(self) -> None:
        if type(self.run_id) is not int or self.run_id <= 0:
            raise ValueError("run_id must be a positive integer")
        if type(self.run_attempt) is not int or self.run_attempt <= 0:
            raise ValueError("run_attempt must be a positive integer")
        if not self.name or not self.name.strip():
            raise ValueError("artifact name must be non-empty")
        if len(self.sha256) != 64 or any(c not in "0123456789abcdef" for c in self.sha256):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        if type(self.size_bytes) is not int or self.size_bytes < 0:
            raise ValueError("size_bytes must be a nonnegative integer")


@dataclass(frozen=True)
class AuditReport:
    """Report bytes plus the audit's acceptance result."""

    content: bytes
    accepted: bool

    def __post_init__(self) -> None:
        if type(self.accepted) is not bool:
            raise TypeError("accepted must be a boolean")
        if not isinstance(self.content, bytes):
            raise TypeError("report content must be bytes")
        if not self.content:
            raise ValueError("report content must not be empty")


@dataclass(frozen=True)
class AuditJobResult:
    """Separate outcomes; no status is inferred from another status."""

    scan_conclusion: str
    primary_artifact_preserved: bool
    audit_status: str
    report_upload_status: str
    report_sha256: str | None = None
    audit_error: str | None = None
    report_upload_error: str | None = None


class AuditJobCancelled(RuntimeError):
    """Injected cancellation boundary used by deterministic tests."""


def execute_gamma_audit_job(
    *,
    scan_conclusion: str,
    primary_artifact: PrimaryArtifact | None,
    audit: Callable[[PrimaryArtifact], AuditReport],
    upload_report: Callable[[bytes], None],
) -> AuditJobResult:
    """Audit only when the ingest job preserved the primary artifact.

    The real workflow gates its downstream audit job on the primary artifact
    ID output. A missing artifact therefore skips both audit and report upload;
    scan failure/cancellation does not suppress the audit when that artifact
    was successfully preserved.
    """
    if not isinstance(scan_conclusion, str) or not scan_conclusion.strip():
        raise ValueError("scan_conclusion must be non-empty")

    primary_preserved = primary_artifact is not None
    if not primary_preserved:
        return AuditJobResult(
            scan_conclusion=scan_conclusion,
            primary_artifact_preserved=False,
            audit_status="skipped",
            report_upload_status="not_attempted",
        )

    try:
        report = audit(primary_artifact)
        if not isinstance(report, AuditReport):
            raise TypeError("audit callback must return AuditReport")
    except AuditJobCancelled as exc:
        return AuditJobResult(
            scan_conclusion=scan_conclusion,
            primary_artifact_preserved=True,
            audit_status="cancelled",
            report_upload_status="not_attempted",
            audit_error=f"{type(exc).__name__}: {exc}",
        )
    except Exception as exc:
        return AuditJobResult(
            scan_conclusion=scan_conclusion,
            primary_artifact_preserved=True,
            audit_status="failure",
            report_upload_status="not_attempted",
            audit_error=f"{type(exc).__name__}: {exc}",
        )

    report_digest = hashlib.sha256(report.content).hexdigest()
    audit_status = "success" if report.accepted else "failure"
    try:
        upload_report(report.content)
    except Exception as exc:
        return AuditJobResult(
            scan_conclusion=scan_conclusion,
            primary_artifact_preserved=True,
            audit_status=audit_status,
            report_upload_status="failure",
            report_sha256=report_digest,
            report_upload_error=f"{type(exc).__name__}: {exc}",
        )

    return AuditJobResult(
        scan_conclusion=scan_conclusion,
        primary_artifact_preserved=True,
        audit_status=audit_status,
        report_upload_status="success",
        report_sha256=report_digest,
    )
