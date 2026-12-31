# Agent Instructions

## Read the governing documents first

Before making substantive changes, read:

1. [MASTER_PROMPT.md](MASTER_PROMPT.md) for the workflow invocation, autonomy, materiality and execution protocol.
2. The relevant sections of [prompt.md](prompt.md) for the domain mission, safety boundaries, architecture and technical acceptance criteria. Do not load the entire specification or historical log on every invocation when task-relevant sections are sufficient.
3. [EXECUTION_EFFICIENCY.md](EXECUTION_EFFICIENCY.md) for bounded-session, anti-duplication and evidence-based progress rules.
4. [README.md](README.md) for verified implementation and operational status.
5. [SESSION_LOG.md](SESSION_LOG.md), starting with the latest relevant handoff and enough prior context to understand unresolved work. Do not treat historical log claims as current proof.
6. Any applicable nested instruction files.

If instructions conflict, preserve the paper-only boundary, ledger integrity, explicit risk controls and the stricter safety requirement. Do not silently rewrite the governing prompt to justify an implementation.

## Non-negotiable safety and integrity rules

- This repository is for a simulated paper account only. Never submit real orders, transfer funds, withdraw funds, connect a wallet, sign transactions or mutate an external account.
- Polymarket is the sole designated venue/data source. Use official Polymarket-owned documentation and public API hosts; do not substitute another venue or resume historical Kolshe/Kalshi/perpetuals work.
- Venue access is public/read-only. Do not add authenticated trading, order-submission, wallet, signing or withdrawal capabilities. Any non-GET public read endpoint requires separate security review and tests proving it cannot mutate orders.
- Never commit credentials, secret values, personal tokens or sensitive account data.
- Polymarket outcome tokens are contingent claims with bounded resolution payoffs, not perpetual contracts. Do not carry over perpetual funding, leverage, margin, liquidation or derivative contract-multiplier assumptions.
- Existing account projection is derivatives-only and incompatible with Polymarket. Do not enable paper exposure until outcome-token cash/inventory accounting, market data, resolution, execution and risk controls are implemented and independently validated.
- Agents may choose documented, conservative, versioned **virtual simulation** equity, currency, risk and execution assumptions without routine user guidance. Never represent assumptions as real funds, observed venue facts or a connected Polymarket balance.
- Preserve the event history. Corrections must be auditable; do not reset or rewrite account history to improve reported results.
- Creation/Destruction randomization controls session orientation only. It must not bypass continuous monitoring, safety controls or create activity/liquidation quotas.
- Do not modify resources outside this repository or its explicitly authorized GitHub workflows as a side effect of this work.

## Implementation and verification workflow

1. Inspect current branch/head, recent commits, source, tests, configuration, workflows and operational status before editing.
2. Identify the highest-impact evidence-backed defect or acceptance gap. Prefer the smallest complete fix over broad refactoring.
3. Preserve exact-decimal financial arithmetic and deterministic, fail-closed validation.
4. Add regression tests for defects, including pagination, duplicate identities, stale data, resolution, restart and adversarial cases where relevant.
5. Run source compilation and the complete test suite:
   `python -m compileall -q paper_factory tests`
   `PYTHONPATH=. python -m unittest discover -s tests -v`
6. Inspect the full diff for correctness, unintended scope, secrets, safety regressions and documentation drift.
7. Verify GitHub Actions results for the exact resulting commit. A successful older run does not verify newer code.
8. Update README.md and the relevant domain-status/acceptance sections in prompt.md whenever verified capabilities or limitations materially change; keep MASTER_PROMPT.md focused on workflow execution policy; append concise chronological handoffs to SESSION_LOG.md, preserving all prior entries. Do not embed the historical journal in either prompt.
9. Report completed work, exact evidence, remaining limitations and the next highest-value blocker. Never claim the paper simulation is operational unless end-to-end acceptance requirements have passed.

## Autonomous execution

Use already-authorized repository and CI capabilities to complete routine implementation and verification. Resolve ordinary engineering choices from repository evidence, official documentation and conservative defaults; do not ask the user for routine guidance, approval or manual execution. Ask only when an essential user-only fact or new permission/administrative approval is genuinely required, after completing all safe preparatory and independent work. If an implementation route fails, investigate a materially different authorized route; do not repeat unchanged failures or bypass permissions, secrets, external approvals or safety requirements. Continue independent work and document any genuine external blocker precisely.

Commit only coherent, verified, material changes when authorized. Read-only work needs no commit. Never make cosmetic or status-only changes to satisfy a commit quota.
