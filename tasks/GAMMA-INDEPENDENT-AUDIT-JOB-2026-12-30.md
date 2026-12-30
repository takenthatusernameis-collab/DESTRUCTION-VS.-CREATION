# Separate bounded Gamma snapshot audit job — 2026-12-30

## Objective

Continue issue [#11](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/issues/11) after the 2026-12-30 scan/export failure. The previous workflow ran its independent database audit after snapshot creation, cache save and primary artifact upload in the same 355-minute ingest job. Measured post-scan phases totalled approximately 400.6 seconds, exceeding the nominal five-minute reserve; the audit step was cancelled after a runner shutdown signal.

Move audit execution to a separately bounded GitHub Actions job on a fresh runner. The primary snapshot artifact must remain the sole audit input. This is a workflow architecture proposal; it must not be merged until exact-head CI and red-team review pass.

## Verified starting evidence

- Starting main SHA: `c53eb570915559491aba64330d309332689a18d3935045eae496ab3efb72af44`.
- Complete Actions inventory: pages 1–8 returned 100/100/100/100/100/100/100/88; every page reported total_count=788; 788 records and 788 unique run IDs, zero duplicates; no queued, in-progress, waiting, pending or requested runs.
- Latest Gamma run: [52611515281](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52611515281), terminal failure on head `6ad336bd5666af9f29aedb08824c1de425d1289b23a780139ed94725819759fe`; scan failure was public Gamma HTTP 500.
- Snapshot: 13,367,242,752 bytes; SHA-256 `d7b603366a1733b9407c98cfae1f7453a162a65f5847bd660ad6c7bc90e9725d`; `integrity_check=["ok"]`; zero foreign-key violations; catalogue acceptance not assessed.
- Primary artifact: ID `18191027220`, size 1,304,595,035 bytes, digest `sha256:0b69beaf02dc78b490abc913ebb1254c3aeaa269c724e3a14438d7a2faa12da0`. One authorized download attempt returned opaque `UNKNOWN: Action failed`; no bytes were materialized. Do not retry the same non-transient route.
- The previous audit step was cancelled after a runner shutdown signal. This does not establish why the runner shut down and does not invalidate primary artifact persistence.

## Proposed implementation

- Expose `steps.artifact_upload.outputs.artifact-id` as `jobs.ingest.outputs.primary_artifact_id`.
- Add a separate `audit` job with `needs: ingest` and `if: always() && needs.ingest.outputs.primary_artifact_id != ''`. The gate must not depend on scan success: a failed/cancelled scan can still have a valid primary snapshot artifact.
- Do not introduce a custom timeout override without explicit authorization; the separate job remains bounded by the platform's default job limit. Keep the existing ingest 355-minute and scan 350-minute caps unchanged.
- Download the exact primary artifact by the artifact ID emitted from the ingest job, into a separate path. The download action defaults to the current repository and current workflow run; do not resolve a different artifact by name. Run `paper_factory.gamma_audit` against only the downloaded standalone SQLite snapshot and matching manifest. Do not use the mutable scan database or cache as audit input.
- Upload the independent audit report under a distinct artifact name with `if: always()` and a missing-file warning policy. Preserve the primary artifact regardless of audit or report-upload failure.
- Keep the existing cron, triggers, concurrency group, cancel-in-progress setting, permissions, runner, cache keys, response ceiling and primary artifact contents unchanged.

## Failure-policy coverage

A deterministic Python policy module and tests cover:
1. Scan failure while primary artifact upload succeeded: audit remains eligible.
2. Audit failure: primary artifact preservation remains true and catalogue acceptance stays NOT_ESTABLISHED.
3. Audit-report upload failure: an accepted in-memory report is not treated as durably persisted acceptance.
4. Cancellation after primary artifact preservation: audit remains eligible from the primary artifact output.
5. Missing primary artifact: audit is not eligible and acceptance remains NOT_ESTABLISHED.

The injectable audit orchestration tests execute audit and report-upload callbacks under deterministic injected failure/cancellation, preserving the primary artifact receipt and separate outcomes. They do not emulate the GitHub-hosted runner, Actions job scheduler, artifact service, actual artifact download or platform cancellation. Keep that evidence boundary explicit; add real service-level failure-injection evidence only if an authorized test harness becomes available.

## Verification and merge gates

- Focused and complete Foundation tests pass on the exact PR head. Exact latest PR #56 head `dbad021711b013f5b5badc43deac82e20fe4b053ae1d71a015a8c8c6eaded25b` passed Foundation run [52646648340](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52646648340): compile passed, 395 unit tests passed.
- Inspect exact-head CI jobs and logs; no older green run substitutes for the current head.
- Review the complete workflow diff and tests. Confirm the audit job's `always()`/artifact-ID gate works when ingest concludes failure or cancellation, that the audit downloads the exact artifact ID from the current workflow run, and that artifact output is unavailable when primary preservation failed.
- Confirm the audit job reads only the immutable primary artifact and that audit/report failures cannot mask the scan, snapshot, cache or primary-upload outcomes.
- Verify unchanged schedule, trigger set, concurrency, permissions, existing 350/355-minute caps, cache keys, runner and response ceiling.
- Do not merge while any Gamma run is active. Before any scanner-path merge, reconcile two consecutive complete paginated Actions inventories with stable totals, page vectors and unique run-ID counts.
- Live catalogue acceptance remains NOT_ESTABLISHED until a materialized snapshot independently passes all eight partitions, page/cursor/receipt/rejection provenance, typed identity, event-market relationships, zero conflicts/orphans, SQLite integrity and foreign-key checks, and both completion flags.

## Safety boundary

Public Polymarket read-only data and paper-only research. No authenticated access, wallet, signing, order submission, trading, paper exposure, external automation, workflow dispatch/rerun/cancellation, proxy, undocumented download route, or acceptance-gate weakening.
