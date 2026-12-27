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



## Current implementation status — 2026-12-27 06:55 UTC

- Telemetry, durable retry receipts, checkpoint/SQLite timing, read-only eight-partition progress summaries and the pre-export summary workflow step are implemented on [PR #45](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/pull/45), branch `gamma/telemetry-durable-progress`.
- Exact PR head `c7997fc7bf7f098b91ed9b319aef02fe1c9eaf1229a5fbf66ffc4ff142163101` passed Foundation CI run [52071661293](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52071661293): compile succeeded; **340 unit tests passed**.
- The PR is not merged. It deliberately does not alter the schedule, concurrency, permissions, runner, 355/350-minute limits or per-run cache-key/restore-prefix scheme. It adds only the progress-summary step and progress JSON artifact path to the existing workflow.
- The naturally triggered scan [52069870075](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52069870075), head `9344d888b63c7d9dcaba766991a007d2e972dc31e872219d2f6ba3cd1f3f8e91`, is still `in_progress`. Restore and compile succeeded; the scan step remains active; cache-save and artifact export have not yet run. Do not merge PR #45 or start another scan while this run is active.
- The progress JSON is explicitly non-acceptance evidence. It checks checkpoint JSON syntax, scalar fields and partition identity only, and reports claimed completion, page/hash counts and cursor fingerprints without exposing opaque cursors. It does not fully validate checkpoint internals or claim integrity, foreign-key validity, page-hash/cursor reconciliation, relationship consistency or conflict-free completion.

### Next executable actions

1. Continue observing run #52069870075 at reasonable intervals while independently reviewing the cache restore-prefix behavior and SQLite WAL/SHM export path. Do not idle or dispatch.
2. When run #52069870075 is terminal, inspect its exact job steps, logs, artifact inventory and artifact contents. If an artifact exists, inspect a copy; verify SQLite integrity/foreign keys, all eight partitions, page hashes/cursor continuity, typed identities, links, rejects, uniqueness and reconciliation.
3. If the run is incomplete, merge PR #45 only after the active run is terminal. Its existing push-filtered workflow trigger will naturally start the instrumented resume; do not dispatch/rerun. Verify that the new run restores the latest compatible immutable per-run cache and emits request/page/partition metrics plus the progress summary.
4. Use measured request latency, HTTP status/Retry-After, compressed/decompressed sizes, records/page, adaptive retries, page parsing time, checkpoint/receipt serialization size/time and SQLite transaction time to isolate the actual bottleneck. Do not introduce parallel partition ingestion without separate rate-limit and correctness evidence.
5. Keep issue #11 open and CLOB/paper exposure blocked until the independently inspected database passes every acceptance criterion. If the current run is already complete and accepted, document that exact evidence and avoid unnecessary repeat ingestion.




## Verified historical bottleneck evidence — 2026-12-27 06:58 UTC

The previously retained artifact from run [51315061688](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/51315061688) was downloaded and inspected as a copy. Its SQLite integrity check is `ok`; foreign-key check is empty. It contains only `events:v1:closed=0:limit=100`: 35 contiguous pages, 3,500 unique events, zero rejected/duplicate rows, no markets/tokens/links, and an incomplete checkpoint. Every raw page hash, receipt hash/counter, cursor link and checkpoint page-hash/cursor reference reconciles. This artifact is a valid partial historical checkpoint, not current state or catalogue acceptance.

Historical run logs establish this cache chain:
- 51313896543 restored `polymarket-gamma-Linux-51313663051-1`.
- 51314222693 restored `polymarket-gamma-Linux-51313896543-1`.
- 51315061688 restored `polymarket-gamma-Linux-51314222693-1`.

Thus unique per-run keys plus restore-prefix selection did select the preceding saved cache in this historical sequence. This does not yet prove which exact key or contents active run #52069870075 restored; inspect its restore-step log after terminal status. The direct Actions cache-list endpoint is not exposed by the current GitHub connector (HTTP 400 allowlist rejection).

The historical scan in run 51314222693 failed after about 38 seconds because a nested events response exceeded the 50 MB decompressed-response ceiling at requested page size 100. Its transport error was generic at that historical revision. Run 51315061688 then failed compilation with an indentation error and skipped scanning, but re-saved/re-exported the existing partial checkpoint. Current main has adaptive same-cursor reduction; PR #45 adds measurement and durable successful-page attempt history. Keep the 50 MB ceiling.




The inspected historical failure chain ended in seconds rather than exhausting a six-hour execution window: run 51313663051 failed with HTTP 406 `gzip_required` because large keyset pages required `Accept-Encoding: gzip`; run 51313896543 and 51314222693 then failed on the strict 50 MB decompressed-response ceiling at page size 100; run 51315061688 failed compile with an indentation error and skipped scanning. Current main explicitly negotiates gzip and adaptively halves the page limit on `PublicResponseSizeLimitError`, preserving the same cursor. This is the verified cause for that historical chain only; use new telemetry to measure the current run rather than assuming it has the same bottleneck.




Additional historical measurements: runs 51313663051 and 51313896543 exported the same small 77,824-byte SQLite database with no page rows. Run 51314222693 first produced the 521,269,248-byte, 35-page/3,500-event checkpoint; run 51315061688 re-exported an identical artifact digest after its compile failure, proving no new scan progress. The 35 page receipts span 32.879 seconds (approximately 62 pages/minute and 6,387 events/minute; median inter-page interval 0.763 seconds). This is only the first 35 pages, not a full-workflow benchmark. It points to the oversized subsequent response as the demonstrated blocker rather than generally slow page ingestion.




## Latest verification snapshot — 2026-12-27 07:04 UTC

- PR #45 latest recorded head at this snapshot: `fedf3dea06e8e7d8571dd76bee395d8148989304a8605eab5a501bf69d5a7802`; exact-head CI run 52072510988 passed source compilation and 340 tests. PR remains open/mergeable and unmerged.
- Main scan #52069870075 remains active; restore and compile steps succeeded, scan step still runs, cache-save/artifact steps have not started, artifact inventory is empty. Do not merge or dispatch until it is terminal.
- The active run's restored cache key and terminal artifact are not yet known. Historical restore-prefix behavior is proven by the 513136→513138→513142→513150 logs only.
- After terminal status, inspect the exact current run's restore log and artifact. If incomplete, merge the green telemetry PR after that run ends and follow the single natural push-triggered resume; if complete, perform independent eight-partition acceptance before deciding whether another scan is necessary.




## Project-registry reconciliation

The canonical registry currently marks Gamma project `20261227-011421-002` BLOCKED, so the documented read-only selector would instead return the sole eligible ACTIVE P1 orchestration project `20261227-011421-001`. The explicit recent user request for Gamma timeout/resumability work governs this bounded invocation; no registry status or execution claim was mutated. The Gamma registry blocker/next-action text is stale because run #52069870075 is now active. Do not directly edit the JSON snapshot: a status transition requires the canonical CAS-backed `ProjectRegistryStore` and shared SQLite state, for which no execution adapter/CLI is exposed in this session. After Gamma is reconciled, the next eligible registry task is adversarial validation of `ProjectRegistryStore`; do not claim orchestration is operational.

