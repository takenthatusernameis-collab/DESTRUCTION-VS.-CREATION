# Gamma snapshot PR reconciliation and active-run acceptance — 2026-12-28

## Objective
Finish the inherited issue #11 Gamma recovery task without duplicating scans or merging competing exporter implementations. The immediate engineering candidate is PR #47; PR #48 is a competing export-only design and PR #45 contains useful telemetry/progress work.

## Starting evidence
- Current main at latest verified read: 286d4f003684e4c24c2ad20efac7d3148ea1008e87e371ef8c12bcd77436f005.
- Exact-main Foundation run 52289704900 passed compilation and unit-test steps on that SHA. Foundation only, not catalogue acceptance.
- Complete Actions inventory: seven pages 100/100/100/100/100/100/66; 666 fetched and 666 unique run IDs matched total_count=666.
- Active scheduled Gamma run 52283552331, workflow 465198063, head c6bb703203a93e6b3b66b16ca006ce3bb23bf89d34d32bd71c950bb1659d099d; job 161689382552. Checkpoint restore and compile passed, scan step 6 remains active, cache-save/export pending; no artifact while active.
- PR #47 current implementation branch: gamma/stable-snapshot-export. It restores standalone snapshots into the scan DB and caches/uploads a verified snapshot plus manifest, retaining legacy cache compatibility. Latest source-provenance fix commits: a94a94611406442b4d331be7d9b7c7476a9581d224bc08e57b0ba5f6dba7b934 and 1b3b2af9dae09235bcd86de35f6b58a6fa32796cd62573f1ce38545b94146de8.
- PR #48 is a competing snapshot-export design that still caches live SQLite/WAL/SHM files; do not merge both. Reconcile its unique tests/docs into the canonical candidate or close as superseded only after evidence and issue ownership are preserved.
- PR #45 contains measured telemetry and read-only summary functionality; inspect its unique diff and reconcile safely.
- Historical artifact 17993450988 from run 52092816571 is 2,720,874,656 bytes, SHA-256 a835ea8eca1cbfab456601992d005f66bb61b451e3ceff1485e69450722b0021; authorized artifact download returned opaque UNKNOWN. Metadata only; DB uninspected.

## Ordered execution
1. Refresh complete paginated Actions inventory (page 1 onward; deduplicate IDs; reconcile total_count), then refresh run 52283552331, jobs, steps and artifact inventory. If active, do not merge or push scanner-path changes to main; continue PR review/tests independently and follow the same run to terminal.
2. On terminal, distinguish scan conclusion, cache result, artifact upload, artifact materialization and database acceptance. Inspect any stable snapshot/manifest via authorized routes only.
3. Red-team PR #47 source snapshot: exact source DB/WAL/SHM metadata baseline after backup must match metadata in hash pass; same-size mtime drift between baseline and hashing must fail closed. Latest branch includes this fix and regression; verify exact head and CI.
4. Reconcile PR #47 onto current main after the active run is terminal. Preserve legacy cache restore, prevent stale snapshot recaching after failed export, use backup API and DELETE journal mode, close destination, prove no snapshot sidecars, atomic manifest, separate source/snapshot/artifact digests.
5. Review PR #45 and #48 diffs file-by-file; integrate unique value and tests into one canonical branch. Avoid parallel duplicate implementation lanes.
6. Run focused snapshot tests, compile and full Foundation suite; require CI for exact resulting PR head SHA. Inspect failing logs and repair actual defects.
7. Only when export code/tests pass and no active duplicate exists, allow the next naturally scheduled scan; no manual dispatch/rerun/cancel.
8. Independently inspect snapshot integrity, foreign keys, schema, checkpoint and all eight events/markets × v1/v2 × open/closed partitions; reconcile cursors, page hashes, receipts, rejects, typed identities, links, conflicts/orphans and explicit completion flags.
9. Update README, issue #11 and append-only SESSION_LOG; verify commits/files/CI. Keep #11 open and do not claim catalogue acceptance until every gate passes.

## Acceptance
- Active run and complete Actions inventory reconciled with exact IDs, head SHA and page vector.
- One canonical exporter PR selected; duplicate work reconciled without loss.
- Snapshot and source component manifest verified; no partial/stale output on failures.
- Exact-head Foundation CI passed.
- Independently inspectable artifact/database meets all eight partition and integrity gates, or a precise evidence-backed blocker remains.
- Durable successor handoff created.

## Boundaries
Public Gamma GET only. No auth, wallet, signing, order/trading, CLOB integration or paper exposure. No workflow dispatch/rerun/cancel, schedule/concurrency/permission/runner/cache-key/timeout/50 MB response-ceiling changes, duplicate scan, proxy or undocumented artifact route. Never merge scanner-path changes while an equivalent scan is active. Snapshot integrity alone is not catalogue acceptance.
