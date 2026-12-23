# Destruction vs. Creation

An autonomous, paper-only quantitative trading system governed by two session orientations:

- **Creation — 1/3 probability:** discover, test and introduce justified opportunities.
- **Destruction — 2/3 probability:** challenge, falsify, prune and retire what no longer deserves capital or complexity.

Both orientations act on the same persistent live-market paper account. The probability weighting controls the primary focus of a decision session; it does not prescribe trade frequency, liquidation frequency, capital allocation or a quota of changes.

## Governing specification

See [MASTER_PROMPT.md](MASTER_PROMPT.md). It is the authoritative implementation and operating prompt for this repository.

## Current repository status

**Specification committed; live paper simulation not yet implemented or running.**

This repository was empty when initialized. It currently has no executable simulation engine, market-data adapter, event ledger, strategy runtime, scheduled workflow, account configuration or persisted paper-account history. No paper trades have been created.

Do not describe the system as operational until the implementation and red-team acceptance checks in the master prompt have been completed and verified.

## Safety boundary

- Paper trading only. No real-money orders, transfers or withdrawals.
- No new paper exposure until initial capital, account currency, venue, risk policy, data source and execution assumptions are explicitly configured and validated.
- Never store credentials or secret values in source control.
- Preserve all historical account events and performance records.
