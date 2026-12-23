# Destruction vs. Creation

An autonomous, paper-only quantitative research and trading-simulation factory governed by two session orientations:

- **Creation — 1/3 probability:** discover, test and introduce justified opportunities.
- **Destruction — 2/3 probability:** challenge, falsify, prune and retire what no longer deserves capital or complexity.

Both orientations act on the same persistent paper-simulation account. The probability weighting controls session focus only; it does not prescribe trade frequency, liquidation frequency, capital allocation or a quota of changes.

## Governing specification

See [MASTER_PROMPT.md](MASTER_PROMPT.md). It is the authoritative mission, architecture, safety and execution specification.

## Current venue mandate

**Polymarket public prediction-market data only.** This supersedes all historical Kolshe/perpetual-exchange references. Polymarket markets represent contingent event outcomes through outcome tokens; they are not perpetual futures.

- Gamma API: event/market discovery, metadata, outcomes, token IDs, market status and resolution metadata.
- CLOB public market-data API: token books, side-aware prices, spreads, last trades and historical prices.
- Public market WebSocket: live book, price and lifecycle updates where implemented.
- Data API: supplemental public activity/market research where documented and relevant.

The permitted venue integration is public and read-only. No wallet, authenticated trading, order submission, signing, deposits, withdrawals or external account mutation is permitted.

## Implemented foundation

- Durable, uniform session assignment: 1 selects Creation; 2 or 3 selects Destruction.
- A session retry or restart reuses the previously persisted assignment. Concurrent duplicate starts are idempotent.
- SQLite event ledger with unique event IDs, idempotent appends, ordered events and a SHA-256 hash chain.
- Exact-value discipline: ledger payloads reject binary floating-point values; financial values are stored as decimal strings.
- Deterministic account projection for **single-currency linear derivatives only**. It is not a Polymarket account model.
- Strict account, market-data, execution and risk configuration validation. Passing configuration validation is not equivalent to runtime readiness.
- Venue-neutral normalized instrument, quote and candle contracts with duplicate catalogue/quote checks, timestamp/freshness checks, OHLC validation, exact fixed-interval candle-duration checks, interval-aligned query windows, exact expected candle counts, first/last boundary coverage, and fail-closed detection of gaps, overlaps and out-of-order candles. The generic gateway does not prove venue pagination/source completeness.
- HTTPS-only public JSON GET transport with configured-route allowlisting, no authentication header, no write methods, no redirects and response-size/content-type checks.
- Deterministic additive-exposure risk gate. It is not yet integrated with a Polymarket paper order/execution engine.
- Red-team tests cover session persistence/concurrency, ledger idempotency/tamper detection, account P&L and replay, strict configuration, market-data integrity, transport restrictions and pre-trade risk limits.

Run the suite from the repository root:

    python -m compileall -q paper_factory tests
    PYTHONPATH=. python -m unittest discover -s tests -v

The hash chain is a tamper-evidence check, not an external immutable backup. A trusted out-of-band checkpoint is still required to detect an attacker rewriting or truncating the entire database history.

## Current operational status

**Foundation only — not operational.**

No Polymarket market data has been ingested by a running service and no outcome-token paper account, paper trades or positions exist. Reusable read-only Gamma identity/pagination primitives, the atomic SQLite page store, eight-partition resumable orchestration, cross-partition reconciliation and a CLI entry point are implemented. Run `PYTHONPATH=. python -m paper_factory.gamma_cli --database runtime/polymarket-gamma.sqlite --report runtime/polymarket-gamma-report.json` to resume all eight public Gamma partitions and atomically write a report only after the catalogue run returns. A failed/interrupted run leaves committed SQLite checkpoints available for restart and does not replace a prior successful report. The CLI has been CI-tested but has not yet been run against the live full catalogue; no market data has been ingested by a running service. A repository-owned GitHub Actions workflow runs the same CLI daily at 03:17 UTC (and supports manual dispatch). It restores the latest runner cache containing the SQLite database/WAL sidecars before scanning, saves a run-specific cache afterward (including on failure), and uploads the database/WAL sidecars plus any completed report as a 30-day artifact. The cache is intended to provide cross-run restart continuity; artifacts provide inspectable run outputs. The first live GitHub Actions Gamma attempts (including runs 51312966120, 51313256789 and 51313663051) initially failed with HTTP 406. Bounded response diagnostics established the exact endpoint requirement: CloudFront returns `gzip_required` for `/events/keyset` pages with limit above 50 unless the client sends `Accept-Encoding: gzip`. The client now requests gzip and safely streams decompression under a strict response-size cap. Run 51313896543 passed the 406 stage but exceeded the generic 2 MB decompressed limit; run 51314222693 then persisted 35 event pages and 3,500 unique events before the next nested event page exceeded the 50 MB decompressed cap. Its 47,611,638-byte artifact contained a 521,269,248-byte SQLite database; `PRAGMA integrity_check` returned `ok`, the checkpoint remained incomplete at page 35, and no rejected records were stored. The markets partitions had not started. Foundation run 51314222844 passed on exact implementation SHA `08c4ce64246c2a8a9ec48b23af0dada7632dcd4f003cb9f25399d10c21519f5f` with **148 tests passed**. The adapter is being extended to halve the per-request `limit` only when the typed response-size exception occurs, retry the same opaque cursor without advancing state, and persist the actual per-page request limit in the receipt. The configured 50 MB compressed/decompressed ceiling remains in place. Adaptive resume is committed in implementation SHA `71b514596c1e1038a53b58b9f8332c966b55b34764a49f89add69db872ca30bd`. Foundation run 51315201149 passed on that exact SHA with **150 tests passed**. Gamma run 51315201257 was initially reported as still scanning at 2026-12-23 10:58:42 UTC. Its later terminal state was reconciled on 2026-12-23: the scan step was cancelled at 17:03:19 UTC, checkpoint-cache save succeeded, artifact upload did not complete, and the run published zero artifacts. Its final SQLite contents are therefore not verified. Preserve the official Polymarket-only, public-read-only scope; do not bypass endpoint behavior with proxies or another venue. Malformed records and conflicting duplicate identities are now retained in a dedicated SQLite rejection table with their raw JSON, page number, item index and validation reason. Rejected-record counts persist in version-2 checkpoints (with backward-compatible loading of version 1), survive restart, and force the affected partition and catalogue reconciliation to remain incomplete. This does not yet verify a live full-catalogue ingestion. Existing derivatives-oriented account, configuration and risk primitives must not be treated as compatible with Polymarket or used to create exposure.


**Latest recovery update (2026-12-23 22:52 UTC):** Commit `10c57fd964d1eaf30f6fb5f3a8578247098fa93fa1b9c48c6f6a9eb1ff098e08` makes adaptive Gamma page-size reductions durable. Checkpoint schema v3 records `effective_page_size` while keeping the original scan `page_size` and cursor identity stable; v1/v2 checkpoints remain readable. When a response exceeds the configured cap, the reduced limit is persisted atomically before retrying the same cursor. A restarted scan reuses that lower limit rather than repeating failed oversized requests. This improves interruption recovery; it does not by itself prove faster total ingestion or catalogue completion. Foundation run **51457455736** passed on the exact commit: compilation succeeded and **151 tests passed**. Gamma run **51457455808** is running on the same SHA; checkpoint-restore and compile steps passed, the catalogue scan step is still executing, and no artifact has been published yet. Keep paper exposure disabled until the complete eight-partition scan and reconciliation are verified.

Still required, in dependency order:

1. Verify current official Polymarket API schemas, pagination/cursors, rate limits, timestamp semantics, market status and resolution fields from official documentation.
2. Integrate the Gamma keyset scanner with the new SQLite store, then run and reconcile every event/market × v1/v2 × open/closed discovery partition with restart, count, hash-coverage and duplicate/exclusion reports.
3. Implement public CLOB market-data decoding for books, side-aware prices, spreads and history; reject malformed, stale, incomplete or inconsistent observations.
4. Replace or segregate the linear-derivatives account projection with exact-decimal cash and outcome-token inventory accounting, including fees, buy/sell cashflows, bounded payoff, event-level exposure, resolution, redemption and settlement.
5. Define versioned conservative virtual account, execution and event/token risk assumptions. Clearly label them simulated, not observed market terms, user funds or a connected balance.
6. Implement a paper order/fill lifecycle using executable depth, spread, fees, partial fills, latency and stale-book safeguards; integrate risk checks into every opening path.
7. Add end-to-end recovery, reconciliation, performance reporting and adversarial tests.
8. Start paper exposure only after every required configuration, data, accounting, execution and risk gate has passed.

The historical `config/simulation-policy-v1.toml` is a provisional Kolshe/linear-perpetual policy artifact. Preserve it as historical evidence; do not activate it or reinterpret it as a Polymarket policy. Create a new versioned policy for Polymarket only after its assumptions and accounting semantics are independently specified and tested.

## Safety boundary

- Paper simulation only. No real-money orders, transfers, withdrawals, wallet connections or signing.
- Polymarket integration must remain public/read-only.
- No paper exposure until initial virtual equity, accounting currency, venue data, market constraints, execution assumptions and risk controls are explicitly configured and validated.
- Never store credentials or secret values in source control.
- Preserve all historical account events and performance records.
- Do not infer successful CI from workflow existence; verify a completed run for the exact commit.
