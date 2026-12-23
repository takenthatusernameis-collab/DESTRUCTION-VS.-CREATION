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
- SQLite event-ledger primitive with unique event IDs, idempotent appends, ordered events and a SHA-256 hash chain.
- Exact-value discipline in ledger payloads: binary floating-point values are rejected; financial values should be represented as decimal strings.
- Tests cover the assignment mapping, persistence, retry and concurrency behaviour, event idempotency, exact-value validation and hash-chain tamper detection.

Run the current test suite from the repository root:

    PYTHONPATH=. python -m unittest discover -s tests -v

The hash chain is a tamper-evidence check, not an external immutable backup. A trusted out-of-band checkpoint is still required to detect an attacker rewriting or truncating the entire database history.

## Current operational status

<badge>Foundation only — not operational</badge>

**The live paper simulation has not been implemented or started. No market data has been ingested and no paper trades have been created.**

The current code does not yet include typed financial events or account projections, a market-data adapter, instrument-universe reconciliation, a paper execution engine, portfolio/risk controls, a strategy/research runtime, scheduled observations, or end-to-end account reporting.

The repository has no configured market venue, initial capital, account currency, risk policy or agent runtime. Do not invent these values or claim the account is running. Until the required configuration and full acceptance checks exist, the system must remain in a non-trading research/data-observation state.

## Safety boundary

- Paper trading only. No real-money orders, transfers or withdrawals.
- No new paper exposure until initial capital, account currency, venue, risk policy, data source and execution assumptions are explicitly configured and validated.
- Never store credentials or secret values in source control.
- Preserve all historical account events and performance records.
- Any eventual live-market adapter must be separated from real trading endpoints and credentials.
