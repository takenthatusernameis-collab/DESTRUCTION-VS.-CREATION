# Agent Instructions

## Read the governing documents first

Before making substantive changes, read:

1. [README.md](README.md) for the verified implementation and operational status.
2. [MASTER_PROMPT.md](MASTER_PROMPT.md) in full. It is the authoritative mission, safety, architecture, and acceptance specification for this repository.

Follow any more-specific instruction files discovered in subdirectories as well. If instructions conflict, preserve the paper-only boundary, ledger integrity, explicit risk controls, and the stricter safety requirement. Do not silently rewrite the governing prompt to justify an implementation.

## Non-negotiable safety and integrity rules

- This repository is for a simulated paper account only. Never submit real orders, transfer funds, withdraw funds, or mutate an exchange account.
- Do not add real order endpoints, trading credentials, or authenticated trading capabilities. Prefer public, read-only market-data interfaces.
- Never commit credentials, secret values, personal tokens, or sensitive account data.
- Kolshe is the user-designated intended perpetual-derivatives venue. Verify its exact official identity and specifications from exchange-owned sources; never fabricate its identity or substitute another venue. Agents may choose documented, conservative virtual simulation equity, currency, risk and execution assumptions, but must never represent them as real funds, observed exchange facts or user-approved real-world risk limits. Never fabricate market data, fills, metrics, test results or runtime status.
- Do not enable new paper exposure until Kolshe's official identity and instrument rules are verified, every required virtual-account, data, execution and risk setting is configured and validated, and deterministic risk checks are enforced at every opening path. Agents are authorized to select conservative, versioned simulation defaults without asking the user for routine guidance.
- Preserve the event history. Corrections must be auditable; do not reset or rewrite account history to make results look better.
- Creation/Destruction randomization controls session orientation only. It must not bypass continuous monitoring, safety controls, or create activity/liquidation quotas.
- Do not change external automations, scheduled applications, or unrelated repositories as a side effect of this work.

## Implementation and verification workflow

1. Inspect the current branch, working state, recent commits, relevant source, tests, configuration, workflows, and operational status before editing.
2. Identify the highest-impact evidence-backed defect or acceptance gap. Prefer the smallest complete fix over broad refactoring.
3. Preserve exact-decimal financial arithmetic and deterministic, fail-closed validation.
4. Add regression tests for defects, including restart, duplicate, stale-data, boundary, and adversarial cases where relevant.
5. Run source compilation and the complete test suite:
   `python -m compileall -q paper_factory tests`
   `PYTHONPATH=. python -m unittest discover -s tests -v`
6. Inspect the full diff for correctness, unintended scope, secrets, safety regressions, and documentation drift.
7. Verify GitHub Actions results for the exact resulting commit. A successful older run does not verify newer code.
8. Update README.md and the repository-specific baseline in MASTER_PROMPT.md whenever verified capabilities or limitations materially change.
9. Report completed work, exact evidence, remaining limitations, and the next highest-value blocker. Never claim the paper simulation is operational unless the end-to-end acceptance requirements in MASTER_PROMPT.md have actually passed.

## Autonomous execution

Use already-authorized repository and CI capabilities to complete routine implementation and verification. When a tool path fails, investigate another authorized route rather than defaulting to manual steps. Do not ask the user for routine guidance or manual execution. Use Kolshe as the designated venue, verify its official identity, and autonomously choose conservative versioned virtual-account and risk defaults. Never bypass missing credentials, permissions, external approvals, unresolved venue identity, or execution safeguards. Continue independent work and document any genuine blocker precisely.
