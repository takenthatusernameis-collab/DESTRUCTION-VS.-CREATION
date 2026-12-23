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
- The projection fails closed on unknown event types, duplicate initialization, non-monotonic replay, mismatched contract multipliers, unsupported quote currencies and incomplete marks. Equity and exposure are not reported as complete while an open position lacks a mark.
- PaperAccountProjection.from_ledger(...) verifies the full ledger hash chain before replaying the account.
- Tests cover random assignment, persistence/retries/concurrency, ledger idempotency and tamper detection, long/short P&L, partial close/reversal accounting, fees/funding, initialization, missing marks and unsupported currencies.

Run the current test suite from the repository root:

    PYTHONPATH=. python -m unittest discover -s tests -v

The hash chain is a tamper-evidence check, not an external immutable backup. A trusted out-of-band checkpoint is still required to detect an attacker rewriting or truncating the entire database history.

The account projection is not a spot-accounting engine, does not support FX conversion, does not enforce margin or order risk limits, and is not an execution simulator. Those functions require separate instrument-aware implementations and tests. Do not treat this foundation as a complete account engine.

## Continuous integration

A GitHub Actions workflow runs Python compilation and unit tests on pushes to main, pull requests to main, and manual workflow dispatch. The first run passed. Subsequent code changes are checked by the same workflow.

## Current operational status

**Foundation only — not operational.**

The live paper simulation has not been implemented or started. No market data has been ingested and no paper trades have been created.

Not yet implemented: market-data adapter, instrument-universe reconciliation, exchange-specific contract metadata, execution simulator, risk and margin controls, complete equity/attribution reporting, strategy/research runtime, scheduled observations and an autonomous agent runtime.

The repository has no configured market venue, initial capital, account currency, risk policy or agent runtime. Do not invent these values or claim the account is running. Until the required configuration and full acceptance checks exist, the system must remain in a non-trading research/data-observation state.

## Safety boundary

- Paper trading only. No real-money orders, transfers or withdrawals.
- No new paper exposure until initial capital, account currency, venue, risk policy, data source and execution assumptions are explicitly configured and validated.
- Never store credentials or secret values in source control.
- Preserve all historical account events and performance records.
- Any eventual live-market adapter must be separated from real trading endpoints and credentials.
