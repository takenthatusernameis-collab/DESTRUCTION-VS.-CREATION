# Gamma runtime, telemetry, and durable-resume engineering (P0)

## Mission

Make the official public Polymarket Gamma catalogue ingestion finish reliably within a bounded GitHub Actions execution, and make every completed page durable and resumable across runs. Diagnose the actual runtime bottleneck with measurements; do not guess from elapsed time. The end state is an independently inspectable, conflict-free catalogue satisfying the unchanged eight-partition acceptance gate.

This task is the successor to issue [#11](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/issues/11). Complete the assigned engineering work, verify it, commit the substantive result, and prepare the next session's concrete task.

## Authorized workflow change already applied

Commit [9344d888b63c7d9dcaba766991a007d2e972dc31](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/commit/9344d888b63c7d9dcaba766991a007d2e972dc31) updates `.github/workflows/gamma-ingestion.yml`:
- Job hard timeout: **355 minutes**.
- Catalogue scan step timeout: **350 minutes**, leaving a five-minute reserve for cache and artifact persistence.
- The existing per-page SQLite transaction/checkpoint path, cache restore, cache save and artifact upload are retained.
- Existing schedule, concurrency group, permissions, runner, trigger set and page-size setting are otherwise unchanged.

The workflow push trigger may naturally start a run from this commit. Reconcile that run before considering any additional scan. Do not dispatch or rerun a duplicate.

## Required engineering outcomes

### 1. Measure the actual bottleneck

Instrument every Gamma GET request and every successfully received page. Record, with bounded and structured diagnostics:
- request start/end and elapsed milliseconds;
- HTTP status where available and retry/error class;
- compressed bytes received and decompressed bytes parsed (or the most accurate safe equivalents available from the transport);
- collection, protocol version, closed/open partition, requested cursor fingerprint or safely represented cursor, requested/effective page limit;
- response item count, unique records, duplicates and rejected records;
- page number, durable cursor advancement, cumulative records/pages, and throughput;
- per-partition start/end time, elapsed time, totals, current checkpoint and completion state.

Do not log credentials, authorization data, personal data or unbounded raw response bodies. Preserve existing raw-page hashes and receipts. Metrics must distinguish failed requests from successful pages and must not invent a response size when it is unavailable.

### 2. Durable progress and resume semantics

The existing `GammaDiscoveryStore.save_page` transaction commits each raw page, parsed identities, receipt and successor checkpoint atomically. Preserve and test that invariant.

Ensure each run:
- restores the newest valid compatible cache/checkpoint;
- validates checkpoint schema, partition identity, cursor and page hashes before continuing;
- resumes at the exact last committed opaque cursor without replaying completed pages;
- persists adaptive effective page-size reductions without advancing or rewriting the cursor;
- never treats a cache-save success message as proof of catalogue completeness;
- exports SQLite database plus any required WAL/SHM state safely, and produces an independently inspectable artifact on every terminal scan outcome where GitHub Actions permits it.

The 350-minute scan-step cap must leave the five-minute job reserve for cache-save and artifact-upload steps. Add an explicit checkpoint/progress summary before export if it can be done without compromising database consistency. Do not introduce a cache-key scheme that causes concurrent jobs to overwrite or race each other's checkpoint. Explain the cache immutability/restore-prefix behavior and prove that the next run restores the latest valid snapshot.

A page committed locally but not exported before a hard runner loss may be lost; measure and minimize this exposure. Do not claim stronger durability than the actual persistence mechanism provides.

### 3. Oversized responses and adaptive pagination

- Keep the strict existing 50,000,000-byte compressed/decompressed response safety ceiling unless measured evidence and tests justify a different safe design; do not simply remove or raise the cap.
- On `PublicResponseSizeLimitError`, reduce the effective page limit adaptively and retry the *same opaque cursor*.
- Persist the reduced effective limit before retrying so a restart does not repeat known oversized requests.
- Record every attempted limit, failed size-limit attempt and successful page's actual request limit.
- Never skip a cursor, advance a cursor on a failed request, truncate a response silently, or drop/reclassify malformed records to force acceptance.
- If limit=1 still exceeds the ceiling, stop safely with a precise diagnostic and preserve the last valid checkpoint.

### 4. Runtime diagnosis and optimization

Use measured request duration, response sizes, records/page, partition progress and throughput to determine why prior scans did not finish within six hours. Separate:
- remote API latency / rate limiting;
- large nested event responses;
- page-size retries;
- local JSON parsing and hashing;
- SQLite transaction/write cost;
- checkpoint serialization size/cost;
- partition volume imbalance;
- workflow export overhead.

Implement only measured, bounded improvements. Avoid concurrency/parallel partition ingestion unless a separate correctness and rate-limit analysis demonstrates it is safe and necessary. Keep the existing opaque keyset cursor semantics.

### 5. Eight-partition completion and independent verification

Run/resume all eight partitions:
- events × v1 × open and closed;
- events × v2 × open and closed;
- markets × v1 × open and closed.

Independently inspect the resulting SQLite database and report:
- `PRAGMA integrity_check` = `ok`;
- `PRAGMA foreign_key_check` has no violations;
- all eight partitions exist and are complete;
- page counts, page hashes and cursor continuity reconcile;
- response/page receipt counts reconcile with unique, duplicate and rejected counts;
- effective page-size history and all retry attempts are auditable;
- event↔market links, condition identity and typed CTF/v2 outcome identity are consistent;
- no unresolved uniqueness conflicts or orphan references;
- `ingestion_complete=true` and conflict-free `complete=true` are both explicit and independently supported.

No CLOB integration or paper exposure until every criterion passes.

## Validation

1. Add focused unit tests for request/page metrics, successful and failed request accounting, adaptive retry at the same cursor, persistence of effective page limits, interruption immediately after a committed page, restart without replay, cache/artifact export behavior, and progress summaries.
2. Test oversized compressed and decompressed responses; verify limit=1 failure preserves the previous checkpoint.
3. Test that malformed/rejected records remain visible and prevent acceptance.
4. Test that no metrics feature changes the raw response hash, receipt provenance, cursor, or identity semantics.
5. Run the full repository test suite and compile checks.
6. Verify exact resulting `main` SHA and Foundation CI; inspect the actual run logs/artifacts and database. A green Foundation run alone is not catalogue acceptance.
7. Red-team the implementation for silent data loss, cursor advancement on error, stale-cache selection, SQLite WAL loss, duplicate page writes, cache-key collisions, misleading progress, and accidental weakening of the eight-partition gate.

## Execution protocol

- Reconcile current `main`, open issue #11, existing workflow runs and current cache/artifact evidence before editing.
- Do not dispatch/rerun a scan while the naturally triggered workflow run from commit 9344d888b63c7d9dcaba766991a007d2e972dc31 is active. Follow that exact run.
- Continue independent local tests and diagnosis while a run is active; do not idle or defer to another cron.
- If the current run is already terminal, inspect its exact artifacts/checkpoint before deciding whether a new run is necessary. A new run may only be initiated through the existing authorized workflow trigger after confirming no active duplicate and after code/tests are ready.
- Do not claim completion until the eight-partition independent acceptance passes.
- Commit substantive code/tests/docs, verify the commit and changed files, update README/append-only SESSION_LOG with verified facts, and leave issue #11 open until acceptance passes.
- Prepare the next agent task around the actual remaining dependency. Never hand off another passive wait instruction.

## Boundaries

Public Gamma HTTPS GET only. No authenticated Polymarket access, wallet, signing, orders, trading, positions or paper exposure. No CLOB integration before catalogue acceptance. No proxy, edge-control bypass, private endpoint, secret, credential or undocumented API. Do not weaken response-size, provenance, identity, reconciliation or eight-partition acceptance safeguards. Do not change the existing cron schedule, concurrency policy, permissions, runner, external automations or unrelated workflows. The 355-minute job cap and 350-minute scan-step cap in commit 9344d888b63c7d9dcaba766991a007d2e972dc31 are the only currently authorized workflow timeout settings.

## Agent checkpoint — 2026-12-27 09:10 UTC

- Gamma run [52069870075](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52069870075): job ingest / 161001990883 remains in_progress; restore, checkout, Python setup and compile succeeded; scan step 6 active; cache-save and artifact export steps 7–8 pending; artifact list empty because export has not run. Do not dispatch, rerun, cancel, merge scanner-path changes or push to main while it remains active.
- PR [#45](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/pull/45) latest recorded head c7997fc7bf7f098b91ed9b319aef02fe1c9eaf1229a5fbf66ffc4ff142163101 has successful exact-head Foundation run 52071661293 (compile + 340 tests). Live compare against main reports diverged, 43 commits ahead and 2 behind, merge base b22cf8050fc1d194db6831e92c71afcddab3a17e433e4a6ac1895dae3ed3897f; this is not merge-readiness proof.
- Independent static red-team review confirms observer exceptions are isolated; cursor values are SHA-256 fingerprinted in telemetry; compressed and expanded response limits remain 50,000,000 bytes; adaptive size-limit retries reuse the same cursor and persist attempt history; per-page raw JSON, receipt and checkpoint remain transactionally stored. Progress summary is diagnostic only and must not be treated as catalogue acceptance. No confirmed code defect established; local tests not run in this tool session.
- Prompt strengthened to require exact active-run refresh, same-session independent PR review, live head/diff/CI review, no main push that can overlap a scanner, and terminal artifact reconciliation before merge. Prompt improvement is on isolated branch agent/gamma-active-run-pr-review-2026-12-27; do not merge during active scan.

### Next session — executable continuation

1. Refresh exact run 52069870075 job/step/artifact state; continue following it if active. Do not trigger another Gamma run or alter workflow controls.
2. If terminal, inspect restore and scan logs, artifact inventory, progress JSON and database copy. Verify SQLite integrity/foreign keys, all eight partitions, page/cursor/hash/receipt reconciliation, rejected records, typed identity, event-market links, conflicts/orphans and both completion flags.
3. Refresh PR #45 head and compare against live main; review full diff and exact-head CI. Reconcile its two-behind ancestry and current main changes only after active scan/artifact reconciliation. Merge scanner-path changes only if tests and no-overlap gate pass; then follow the single naturally triggered run and inspect artifacts.
4. If run failed, was cancelled, or exported no inspectable checkpoint, continue measured diagnosis and focused regression engineering in the same session. No passive wait-only successor. Keep issue #11 open and project Foundation-only until catalogue acceptance.

2026-12-27 09:11 UTC: fresh job-log download for active Gamma job 161001990883 returned HTTP 404 BlobNotFound while run/job metadata still reports scan step in_progress. This is log-access limitation, not evidence of failure. Follow same run; inspect logs/artifact after terminal. No retry/dispatch or workflow change.
