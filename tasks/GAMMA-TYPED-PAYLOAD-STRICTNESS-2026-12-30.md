# Gamma typed payload normalization: fail closed on missing version and malformed named outcomes — 2026-12-30

## Objective
Tighten the parser contract for Gamma market records so a partition filter cannot synthesize a missing per-record protocol version, and event-shaped named outcome maps must represent exactly the documented binary YES/NO pair.

## Starting evidence
- Main at start: `b06cb684d5c8de12e46466d195f3a894ebe90de97e524c4361159b9102280f6a`.
- Active naturally triggered Gamma run: [#52699520882](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52699520882), merge head `bb2578b3475411e85b0de6bf00eb9a7aae3e161f10f00f885dc71c68160a7c15`; scan step 7 was active at 07:53 UTC. Do not dispatch, rerun, cancel, merge scanner-path changes, or alter workflow controls while it is active.
- Official docs checked 2026-12-30: [Discover Markets](https://docs.polymarket.com/market-data/discover-markets) documents event-shaped markets with named outcome objects and market-shaped records with ordered ID arrays; [Market Details](https://docs.polymarket.com/market-data/market-details) states version-selected IDs, positional alignment and unsupported versions fail closed.
- Existing parser in `paper_factory/polymarket.py` currently defaults missing/null `market.version` to `requested_version` and accepts any mapping of named outcomes, including partial or extra labels. The active partition query is not per-record identity evidence.

## Implementation
- Require an explicit non-empty supported `market.version` on every parsed market record and exact match with `requested_version`; do not infer it from the request filter.
- For named event-shaped outcome maps, require exactly one case-insensitive YES and one NO key; reject missing, duplicate-normalized or extra members.
- Preserve typed identifiers, raw payload hashes, ordered array mapping, public-read-only scope and all existing cursor/provenance semantics.
- Add deterministic tests for omitted/null version, partial YES/NO, extra outcome, label ambiguity, and retain valid v1/v2 named mapping coverage.

## Acceptance
- Focused Polymarket parser tests and full Foundation suite pass on the exact final PR head.
- Existing array-shaped multi-outcome tests remain unchanged and pass; this strict YES/NO rule applies only to the official named event outcome shape.
- Unknown/missing versions fail closed without synthesizing identity.
- README and append-only SESSION_LOG record exact run inventory, active scan state, changed files, commit/head, exact CI evidence and the next dependency.
- No Gamma dispatch/rerun/cancellation, scanner workflow control change, authenticated access, CLOB integration or paper exposure.

## Next dependency
After this parser contract passes exact-head CI and is integrated safely, continue following Gamma run #52699520882 to terminal and independently inspect its primary snapshot/artifact; only then perform the full eight-partition SQLite, provenance, rejection-ledger, typed-identity and conflict/orphan acceptance audit.


## Terminal-run reconciliation and current-main integration — 2026-12-30 19:06 UTC

- Current main at reconciliation: `e072d2a1066a30042624ee6c8bad98f23a462e7e02b1bde2ba8474519245462c`. The current parser PR head has been reconciled onto that main ancestry; the resulting comparison against `main` is exactly three files: `paper_factory/polymarket.py`, `tests/test_polymarket.py`, and this task record. No stale README, SESSION_LOG, prompt, workflow, or walk-forward changes are carried in the final tree diff.
- Gamma run [#52732513057](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52732513057) is terminal **cancelled**. Its scan step 7 concluded **failure**; snapshot finalization step 8 was still in progress when the run ended; progress/cache/primary artifact steps did not complete. The independent audit job failed to download the primary artifact. The only artifact is audit report [18269940277](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/52732513057/artifacts/18269940277), 285 bytes, SHA-256 `b5d4139c14b3f540ff36d35f57a95ddfb8a2a77710e20122a2fabbbe2575a9b2`; it is not the primary SQLite catalogue. Catalogue acceptance remains **NOT_ESTABLISHED**.
- The retrieved ingest-job log exposed a final observed progress event at 18:42:38 UTC: events/v1/open, page 8,634, 863,400 unique records, 0 duplicates/rejections, cursor advanced. The log response ended at that event despite the run terminating at 19:02:59 UTC; therefore the precise scan failure cause and later checkpoint/artifact behavior are not inferred. No complete inventory or full catalogue coverage is claimed.
- The PR branch is reconciled to current main ancestry at commit `cd2000a1fca055b9313173bcb6f88701a5cf9508b98432b13704a14555956865`. A compare against main reports 18 commits ahead, 0 behind, with exactly the three task-relevant paths above. The first current-main-based Foundation run has not yet been observed for this exact head; do not claim tests passed until exact-head CI is recorded.
- **Next action:** obtain Foundation CI on the exact PR head, inspect focused parser regressions and full-suite result, then merge only after clean exact-head verification. Keep issue #11 open; investigate the scan-step failure and primary-artifact preservation separately. No ingestion dispatch/rerun/cancellation, workflow-control change, CLOB integration, authenticated access or paper exposure is authorized.
