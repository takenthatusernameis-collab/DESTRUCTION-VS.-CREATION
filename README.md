# Destruction vs. Creation

An autonomous, paper-only quantitative trading system governed by two session orientations:

- **Creation — 1/3 probability:** discover, test and introduce justified opportunities.
- **Destruction — 2/3 probability:** challenge, falsify, prune and retire what no longer deserves capital or complexity.

Both orientations act on the same persistent live-market paper account. The probability weighting controls the primary focus of a decision session; it does not prescribe trade frequency, liquidation frequency, capital allocation or a quota of changes.

## Governing specification

See [MASTER_PROMPT.md](MASTER_PROMPT.md). It is the authoritative implementation and operating prompt for this repository.

## Implemented foundation

- Durable, uniform session assignment: 1 selects Creation; 2 or 3 selects Destruction.
- A session retry or restart reuses the previously persisted assignment. Concurrent duplicate starts are idempotent.
- SQLite event ledger with unique event IDs, idempotent appends, ordered events and a SHA-256 hash chain.
- Exact-value discipline: ledger payloads reject binary floating-point values; financial values are stored as decimal strings.
- Deterministic account projection for **single-currency linear derivatives only**: explicit paper-account initialization, fills, average entry price, partial closes, position reversals, realized/unrealized P&L, fees, funding and gross/net notional. Every fill invalidates the affected position's previous mark; equity and exposure valuation remain unavailable until a later mark event is recorded.
- Strict account, market-data, execution and risk configuration validation. Capital, currency, venue, product scope, public data routes, execution costs and risk limits must be explicitly supplied. Unknown keys, live mode, invalid values and unsafe URLs are rejected.
- The example TOML is intentionally incomplete; it is a template, not an active configuration. Passing configuration validation is not equivalent to runtime readiness.
- Venue-neutral normalized instrument, quote and candle contracts with duplicate catalogue/quote checks, complete coverage of requested quotes, timestamp/freshness checks, OHLC validation, exact fixed-interval candle-duration checks, interval-aligned query windows, exact expected candle counts, first/last boundary coverage, and fail-closed detection of gaps, overlaps and out-of-order candles. Calendar intervals must be normalized by a venue adapter before validation. The generic gateway still does not prove venue pagination/source completeness.
- HTTPS-only public JSON GET transport with configured-route allowlisting, no authentication header, no write methods, no redirects and response-size/content-type checks.
- Deterministic additive-exposure risk gate for gross leverage, gross notional, per-position notional, maximum open positions, daily loss and drawdown. It grants no offset/hedge credit.
- Red-team tests cover session persistence/concurrency, ledger idempotency/tamper detection, account P&L and replay, strict configuration, market-data integrity, transport restrictions and pre-trade risk limits.

Run the suite from the repository root:

    PYTHONPATH=. python -m unittest discover -s tests -v

The hash chain is a tamper-evidence check, not an external immutable backup. A trusted out-of-band checkpoint is still required to detect an attacker rewriting or truncating the entire database history.

The account projection is not a spot-accounting engine, does not support FX conversion, does not enforce margin or order risk limits, and is not an execution simulator. The additive risk gate is not yet integrated with an order/execution engine. The public JSON transport does not itself decode any venue's response schema into normalized market-data models. These components are foundation primitives, not a complete account system.

## Continuous integration

GitHub Actions runs Python compilation and the unit suite on pushes to main, pull requests to main, and manual workflow dispatch. Check the Actions tab for the latest run; do not infer success from the existence of the workflow.

## Current operational status

**Foundation only — not operational.**

The live paper simulation has not been implemented or started. No market data has been ingested and no paper trades have been created.

Still required:

1. Resolve the exact official identity of **Kolshe**, the user-designated perpetual-derivatives venue, and verify its official domain, public API documentation and complete perpetual instrument catalogue. Do not substitute another venue if the identity cannot be verified.
2. Implement and independently test Kolshe's official public market-data adapter/decoder and instrument catalogue reconciliation.
3. Reconcile the provisional versioned policy with the verified Kolshe product, quote/settlement currency, fee schedule and contract mechanics. Any change must create a new policy version. Do not promote it to active account configuration until the official venue, data, execution and risk prerequisites are verified.
4. Implement instrument-specific contract, fee, funding, precision, margin and liquidation mechanics.
5. Implement a paper order lifecycle and conservative fill simulator with latency, spread, slippage, partial fills and restart recovery.
6. Integrate the deterministic risk gate into every opening-order path and implement instrument-aware risk checks.
7. Produce complete equity, exposure, drawdown and strategy attribution reports.
8. Add the research/strategy lifecycle and autonomous runtime.
9. Add the five-minute observation loop, idempotent daily decision cycle and operational recovery tests.

Kolshe is the designated venue, but its exact official identity must be verified before venue integration. The agents have standing authority to select conservative, versioned virtual-account, execution and risk defaults without further routine human guidance. These are simulation conventions, not real funds or exchange-account settings. Until the official venue identity and all critical settings/tests are complete, the system must remain in a non-trading research/data-observation state.

## Safety boundary

- Paper trading only. No real-money orders, transfers or withdrawals.
- No new paper exposure until initial capital, account currency, venue, risk policy, data source and execution assumptions are explicitly configured and validated.
- Never store credentials or secret values in source control.
- Preserve all historical account events and performance records.
- Any eventual live-market adapter must be separated from real trading endpoints and credentials.
