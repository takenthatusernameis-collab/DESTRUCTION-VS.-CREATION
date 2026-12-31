# Gamma runtime, telemetry, and durable-resume engineering (P0)

## Mission


## Execution evidence — 2026-12-31, run 52821019403

The current-main Gamma push run [52821019403](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52821019403) was reconciled after PR #67's identity-hardening merge. Its primary ingest job `163506507247` is terminal `cancelled`; scan step 7 is `failure`, while snapshot step 8 is anomalously reported `in_progress` and later export/cache steps are pending. Do not treat the job's cancelled conclusion as a complete per-step terminal record.

Authorized job-log retrieval succeeded (19,901,996 characters; 22,482 lines). The run began at 2026-12-30 19:13:52 UTC. Latest page telemetry is 2026-12-31 00:55:38 UTC, approximately 5 h 41 m later, and records the events/v1/closed=true partition at page 11,099, 1,109,584 unique records, 316 cumulative rejected records, 0 duplicates, and incomplete checkpoint. Its checkpoint JSON was 89,748,992 bytes; measured serialization 1,286.374 ms; SQLite transaction 1,414.923 ms; persistence callback 3,183.086 ms. Page throughput was about 32.5 pages/minute. Earlier events/v1/closed=false completed 41 pages, 4,027 records, with 11 rejected records. These are log-observed partial progress only; no other six partitions are evidenced complete and rejections block acceptance.

The independent audit job `163695826046` failed at downloading the primary artifact. Its separate 285-byte artifact `18293606975` was successfully downloaded and inspected; ZIP SHA-256 `4305796a7ca6ff74ca7d62fdadff4b856d8f2506dfd8297d2fb7ec9df4e003ec`. Report JSON says `accepted=false`, error `GammaAuditError: database is missing or empty`. This is evidence that the audit had no usable database input, not a successful audit. The primary snapshot/database artifact is absent from the listed artifacts.

## Next bounded engineering action — compact durable checkpoint head

Use the measured checkpoint growth to implement a small checkpoint-head representation while retaining all page hashes, opaque cursors, receipts, rejection records, adaptive page-size history and typed identities in normalized append-only SQLite tables. Keep page data, identity rows, receipt, rejection accounting and the successor checkpoint head in one atomic transaction. Reconstruct the existing public GammaCheckpoint exactly from normalized durable rows for compatibility and audit. Add legacy-format restore tests, exact cursor resume, duplicate/conflict detection, rollback, forced interruption and deterministic 2k–10k page scale tests. Demonstrate bounded checkpoint-head bytes/page and approximately linear cumulative serialization—not physical disk I/O—without dropping provenance. Do not alter workflow controls or start another scan until code and exact-head CI are ready; then obey the existing no-overlap gate.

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

### 4A. Measured checkpoint write amplification — mandatory follow-through

The 2026-12-30 scheduled run [#52732513057](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52732513057) exposed a concrete persistence-cost signal in the available job log (job 163282959654, log window 13:02:49–16:00:25 UTC): 6,199 page callbacks were recorded. Across those callbacks, checkpoint JSON bytes summed to **152,798,807,832 bytes** (about 152.8 GB of checkpoint JSON serialized cumulatively); measured checkpoint serialization time summed to **2,388,615.286 ms** (about 39.8 minutes); SQLite transaction time summed to **4,667,786.666 ms** (about 77.8 minutes); total persistence-callback time summed to **8,001,574.155 ms** (about 133.4 minutes). The final observed events/v1/closed=true page was 6,158 with 615,800 cumulative unique records, 0 rejections, 49,695,109 checkpoint JSON bytes, 802.666 ms serialization, 1,527.636 ms SQLite transaction and 2,631.965 ms callback. The events/v1/closed=false partition had completed 41 pages and 4,061 unique records.

These are measured log totals, not a claim that the full scan or catalogue completed. At the last available log event, only the events/v1 open and closed partitions had page telemetry; the other six partitions were not evidenced as complete. At the current run check, run #52732513057 and job #163282959654 remain in_progress, scan step 7 is active, downstream snapshot/progress/cache/primary-artifact steps are pending, and the run artifact inventory is empty. Continue following this exact run; do not dispatch, rerun, cancel, merge scanner-path changes or change workflow controls while it is active.

The observed cumulative checkpoint serialization volume is consistent with a serious write-amplification risk because the current gamma_store.save_page serializes the full GammaCheckpoint before each page transaction. Confirm the complexity with code and scale tests; do not infer that the 152.8 GB was physical disk I/O. Required follow-through:
- establish the checkpoint JSON growth curve by page number and partition, and quantify cumulative serialization cost versus page count;
- separate checkpoint serialization, SQLite transaction and total callback costs;
- design a compact checkpoint head while retaining page hashes, cursors, receipts, rejections and typed identities in normalized append-only tables within the same atomic page transaction;
- prove exact reconstruction, restore, adaptive limit persistence, conflict detection and rollback across legacy and compact checkpoint formats;
- add deterministic multi-thousand-page scale tests showing bounded checkpoint bytes per page and approximately linear cumulative checkpoint serialization volume, with no provenance loss;
- report measured versus estimated values explicitly.

Do not change the active scanner or workflow while run #52732513057 remains active. Work may proceed on an isolated branch for tests/design that cannot affect the active run. Any eventual scanner-path merge/push must wait until the run is terminal and all snapshot/cache/artifact outcomes have been reconciled. Preserve the existing 50 MB response ceiling, 350/355-minute caps, exact-cursor semantics and eight-partition acceptance gate.

### 5. Eight-partition completion and independent verification

Run/resume and independently account for the full eight-partition Cartesian set (`collection ∈ {events, markets}` × `protocol_version ∈ {v1, v2}` × `closed ∈ {false, true}`):
- events × v1 × open and closed;
- events × v2 × open and closed;
- markets × v1 × open and closed;
- markets × v2 × open and closed.

Do not silently omit the markets/v2 pair. If the official public Gamma contract rejects or does not support a required combination, record the exact response and treat the partition as unresolved until the contract and acceptance definition are explicitly reconciled; do not mark eight-partition completion by counting only six.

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


## Terminal-run export failure and next execution gate — 2026-12-27

### Exact evidence

Gamma run [52069870075](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52069870075), workflow 465198063, head `9344d888b63c7d9dcaba766991a007d2e972dc31e872219d2f6ba3cd1f3f8e91`, is now terminal with job `161001990883` cancelled. The scan step timed out at its 350-minute cap (`12:27:39.955 UTC`). Checkpoint-cache save then failed because `/usr/bin/tar` exited 1. Artifact ZIP creation attempted to process more than 2.8 GB of upload bytes and failed at `12:34:07.603 UTC` with `ENOENT` for the transient `runtime/polymarket-gamma.sqlite-shm` file. The run's artifact inventory is empty. This is measured checkpoint-export failure; no independently inspectable DB was produced and no catalogue acceptance can be claimed.

### Next agent — execute, do not wait

1. Start from the current `main` and inspect the updated PR #45 head and CI. The PR remains the telemetry implementation candidate; do not merge until the terminal-run no-overlap condition and exact acceptance are reconciled.
2. Finish the progress-summary hardening: the summary path must use SQLite URI `mode=ro`, must not initialize schema or mutate journal mode, and missing/corrupt DB cases must fail or report explicit absence without creating an empty catalogue. Add a regression that proves writes through the summary connection are rejected.
3. Implement a bounded consistent snapshot/export path using SQLite's backup API after scan termination. Do not upload a changing `sqlite*` glob or depend on an ephemeral SHM file. Independently validate the snapshot, its hash and exact sizes, and reconcile progress/checkpoint/page/receipt counts. Keep source DB untouched.
4. Quantify snapshot and artifact compression/upload costs against the existing 355-minute job / 350-minute scan limits. Do not change timeout, schedule, concurrency, cache key, permissions or response ceiling without explicit authorization. A safe export optimization or an evidence-backed workflow design proposal is required before any new scan.
5. Run focused regression tests, compile and full Foundation suite; verify exact PR-head CI and red-team sidecar disappearance, concurrent reader/writer, snapshot consistency, cache tar failure and partial artifact failure.
6. Only after code and export tests are ready, inspect the full authorized workflow inventory and verify no equivalent run is active before allowing a naturally triggered next scan. Do not dispatch/rerun a duplicate.
7. On a new terminal run, inspect logs and artifact inventory, independently open the exported snapshot, and apply all eight partition and conflict-free acceptance gates. Keep issue #11 open until every criterion passes.

### Hard boundaries

Public Gamma read-only data only; preserve opaque cursor and page-level transaction semantics, typed outcome identity, raw provenance, the strict 50 MB response ceiling, and the full eight-partition acceptance set. No CLOB integration, authenticated access, wallet, signing, order submission, trading or paper exposure. No workflow schedule/trigger/concurrency/permission/runner/cache-key change or duplicate scan dispatch.
