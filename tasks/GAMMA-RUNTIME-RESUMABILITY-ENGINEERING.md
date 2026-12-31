## Current execution evidence — 2026-12-31 20:24 UTC

PR [#456](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/pull/456) is merged as main commit [5da94f63](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/commit/5da94f634367ac309c778c64085a58c40a44c63c97eb7b69fc50d47cafbf0b08). It combines the SQLite disk-full in-place snapshot fallback, original source DB/WAL/SHM artifact preservation when standalone output is unavailable, audit-runner reconstruction, truthful cache-save telemetry, and exact-type persisted audit validation. The exact PR head passed Foundation CI #53032524900: compilation and 850 tests passed.

The merge naturally triggered Gamma run [#53032708711](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53032708711) and Foundation run [#53032708741](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53032708741). Initial Gamma state: restore, standalone-snapshot verification/restore and compile passed; scan step 7 is active; downstream snapshot/cache/artifact steps are pending; no artifact exists while active. The exact-main Foundation run #53032708741 completed successfully on merge SHA `5da94f634367ac309c778c64085a58c40a44c63c97eb7b69fc50d47cafbf0b08`; compilation passed and the job log confirms 850 tests passed. No workflow was manually dispatched, rerun or cancelled.

This change preserves recovery inputs but does not itself solve the runner's storage ceiling. The previous terminal run #53003869941 failed at 0 MB free with `database or disk is full`; only 2/8 partitions were complete and no database was in its primary artifact. Keep catalogue acceptance `NOT_ESTABLISHED`, issue #11 open, and CLOB/paper exposure disabled. Follow run #53032708711 to terminal; inspect the primary artifact and independent audit; reconcile all eight partitions and every existing acceptance gate. Do not alter scanner/workflow paths or start another scan while this run is active.

---

# Gamma runtime, telemetry, and durable-resume engineering (P0)

## Mission


## Current execution evidence — 2026-12-31 19:11 UTC

The latest scheduled Gamma occurrence [#52950152607](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52950152607) is terminal/cancelled. Primary ingest job `163937536567` reports scan step 7 failed and snapshot step 8 anomalously `in_progress`; no primary DB/snapshot artifact was listed. Independent audit job `164109786963` failed to download the primary artifact. Its only artifact [#18344554496](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52950152607/artifacts/18344554496) was downloaded and inspected: 285-byte ZIP, SHA-256 `efe380ddf812771810b4107715655b731a60f51759c1c2d915ea1ee03be1a19b`; report `accepted=false`, `GammaAuditError: database is missing or empty`. The last available primary-job page event (15:55:27 UTC) is events/v1/closed page 8,625, 861,288 unique records, 312 rejects and zero duplicates. The final scan error is absent from the retrieved job log; do not infer its cause.

The current non-duplicated push run [#53003869941](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53003869941), head `62d69a5de4d22bbf1cca220a6ddd8ef7c6342c77f379ec278a09d0ea6e3ecc87`, remains `in_progress`. Ingest job `164116563124` has scan step 7 active, snapshot/cache/artifact steps pending, and no artifacts. Latest available page event is 19:01:58 UTC: events/v1/closed page 13,642, 1,273,609 unique records, 316 rejects, zero duplicates, request limit 25; checkpoint JSON 494 bytes, serialization 0.041 ms, SQLite transaction 3.499 ms, callback 23.474 ms. The 18:54 observation evidenced events/v1/open page 41, 4,022 unique records and 11 rejects. Six of eight partitions remain unevidenced in the available log window. The 19:07 retrieval showed no newer page event; this is a telemetry freshness gap, not proof of a stalled runner.

## Completed engineering action — compact durable checkpoint head

`paper_factory/gamma_store.py` now writes a compact scalar checkpoint head while retaining page hashes, opaque cursors, receipts, rejections and typed identities in normalized SQLite ledgers. Compact restore replays and validates the normalized history; legacy checkpoint restore remains supported. Existing focused tests cover compact-head persistence/reconstruction, legacy restore and malformed/tampered provenance.

The 3,000-page persist/restore regression now captures actual per-page `save_page` metrics and asserts exactly 3,000 measurements, every checkpoint JSON head below 512 bytes, cumulative checkpoint JSON no greater than 3,000 × 512 bytes, and per-page head-size variation no greater than 32 bytes. A separate regression compares the encoded head for one versus 3,000 historical entries. This supplies a deterministic byte-volume bound rather than a flaky wall-clock threshold.

Current-run telemetry (494 bytes/head) is consistent with the compact design. The older scheduled run's page 8,625 telemetry was 69,616,643 bytes of checkpoint JSON, 1,313.266 ms serialization, 1,647.283 ms SQLite transaction and 3,454.113 ms callback. The current-run page 13,642 telemetry is 494 bytes, 0.041 ms, 3.499 ms and 23.474 ms respectively. This is a cross-run operational comparison, not a controlled benchmark; the deterministic 3,000-page regression is the scale test.

## Next bounded engineering action — terminal snapshot and artifact export

Do not change scanner or workflow paths while run #53003869941 is active. Continue following that exact run non-invasively. Once terminal, inspect the standalone SQLite snapshot, manifest, primary artifact bytes/hash/size and independent audit against all eight partitions, exact cursor/provenance, rejected-record, typed-identity, duplicate/conflict/orphan, SQLite integrity and foreign-key gates.

If the primary artifact is absent again, use the exact failing job step and its logs to identify whether snapshot creation, checkpoint/cache save or artifact upload failed; preserve the audit report and do not infer a root cause from a missing file alone. Develop and test any export repair independently before allowing a naturally triggered later scan. Do not change the 350/355-minute caps, cron, concurrency, permissions, cache identity, 50 MB response ceiling or acceptance rules. Keep issue #11 open and prohibit CLOB integration or paper exposure until independent eight-partition acceptance passes.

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
- Do not dispatch, rerun or cancel a Gamma scan while the current single-flight run #53003869941 is active. Follow that exact run and reconcile its terminal snapshot, manifest, artifacts and independent audit before any later scan decision.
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


### 2026-12-31 20:25 UTC — exact-main Foundation verification

Foundation run [#53032708741](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53032708741) completed successfully on the exact merge commit `5da94f634367ac309c778c64085a58c40a44c63c97eb7b69fc50d47cafbf0b08`: source/test compilation passed and the job log confirms **850 tests passed**. This verifies the merged implementation on main. The documentation-only descendant `a95448c67e3a4952266d80158dc4d6a904289a09439efcf96637c37992491aa0` does not change executable source or tests.

Gamma run [#53032708711](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53032708711) remains `in_progress` at scan step 7; checkpoint restore, standalone snapshot verification/restore and compile passed, while snapshot/cache/artifact steps remain pending. A second authorized log retrieval still returned HTTP 404 `BlobNotFound` for the active job, so no page-level progress, current disk free-space, or live database-size claim is available from this interface yet. The active run has no artifacts while still scanning. Do not interpret this log endpoint failure as scan failure or stall. Follow this same run to terminal and reconcile its final artifact and independent audit.
