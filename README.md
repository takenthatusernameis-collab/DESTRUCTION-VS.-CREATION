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
- Deterministic account projection for **single-currency linear derivatives only**: explicit paper-account initialization, fills, average entry price, partial closes, position reversals, realized/unrealized P&L, fees, funding and gross/net notional.
- Strict account/risk/execution configuration contract. Capital, currency, venue, product scope, public data routes, execution costs and risk limits are all explicit requirements. Unknown keys, live mode, invalid values and unsafe URLs are rejected.
- The example TOML is intentionally incomplete; it is a template, not an active configuration.
- Venue-neutral normalized instrument, quote and candle contracts with duplicate, timestamp, freshness, OHLC and completeness checks.
- HTTPS-only public JSON GET transport with configured-route allowlisting, no authentication header, no write methods, no redirects and response-size/content-type checks.
- Deterministic additive-exposure risk gate for gross leverage, gross notional, per-position notional, maximum open positions, daily loss and drawdown. It grants no offset/hedge credit.
- Tests cover session persistence/concurrency, ledger idempotency/tamper detection, account P&L and replay, strict configuration, market-data integrity, transport restrictions and pre-trade risk limits.

Run the suite from the repository root:

    PYTHONPATH=. python -m unittest discover -s tests -v

The hash chain is a tamper-evidence check, not an external immutable backup. A trusted out-of-band checkpoint is still required to detect an attacker rewriting or truncating the entire database history.

The account projection is not a spot-accounting engine, does not support FX conversion, does not enforce margin or order risk limits, and is not an execution simulator. The additive risk gate is not yet integrated with an order/execution engine. The public JSON transport does not itself decode any venue's proprietary payload into the normalized market-data models. Those functions require separate instrument-aware implementations and tests.

## Continuous integration

GitHub Actions runs Python compilation and the unit suite on pushes to main, pull requests to main, and manual workflow dispatch. Check the Actions tab for the latest run; do not infer success from the existence of the workflow.

## Current operational status

**Foundation only — not operational.**

The live paper simulation has not been implemented or started. No market data has been ingested and no paper trades have been created.

Still required:

- Explicitly selected venue and validated, venue-specific public market-data adapter/decoder.
- Reconciled instrument catalogue and production data-quality/coverage manifest.
- Configured initial virtual capital, account currency, product scope and risk limits.
- Instrument-specific contract, fee, funding, margin and liquidation mechanics.
- Paper order lifecycle and conservative fill simulator with partial fills, latency and slippage.
- Integration of configuration and deterministic risk checks into every opening order path.
- Complete equity, exposure, drawdown and strategy attribution reporting.
- Research/strategy lifecycle and autonomous agent runtime.
- Durable scheduler, five-minute observation loop and idempotent daily decision cycle.
- End-to-end recovery, outage and no-real-order red-team tests.

No venue, account values, execution assumptions or risk limits are selected by this repository. Do not invent them. Until all critical settings and tests are complete, the system must remain in a non-trading research/data-observation state.

## Safety boundary

- Paper trading only. No real-money orders, transfers or withdrawals.
- No new paper exposure until initial capital, account currency, venue, risk policy, data source and execution assumptions are explicitly configured and validated.
- Never store credentials or secret values in source control.
- Preserve all historical account events and performance records.
- Any eventual live-market adapter must be separated from real trading endpoints and credentials.
