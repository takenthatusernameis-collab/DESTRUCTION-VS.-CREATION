# Execution Efficiency Contract

This document supplements `MASTER_PROMPT.md`. It governs recurring link-triggered sessions; the master prompt remains authoritative for mission, data, safety, and paper-only boundaries.

## External cadence and single-flight execution

- The protected sender schedule, cadence, destination, submission behavior and shutdown contract are defined exclusively in `MASTER_PROMPT.md`. This document must not duplicate or reinterpret those values. Repository agents must not inspect or modify the installed external automation as a side effect of repository work.
- A delivered invocation is one bounded work opportunity, not a deadline to interrupt work. Follow the single-flight and skip-busy behavior defined in `MASTER_PROMPT.md`; never queue or replay missed opportunities.
- Treat each delivered link as one bounded invocation. Never start a duplicate workflow, scan, agent, or task because another invocation arrived.
- Do not allow parallel workers to mutate the same branch, files, database, checkpoint, issue, or paper-account state. Preserve existing locks, concurrency, idempotency, and fail-closed behavior.

## Session startup

1. Reconcile current main SHA, README status, latest handoff, highest-priority open issue, relevant source/tests/workflows, and live workflow state.
2. Inspect active/queued runs before dispatch or rerun. If an equivalent run is active, follow that exact run; do not create a duplicate.
3. Reuse current verified evidence. Do not repeatedly reread the entire repository or prompt without a material reason.
4. Choose one primary bounded outcome with explicit acceptance criteria and a concrete verification method. Planning must lead to implementation or a useful diagnostic in the same invocation.

## Evidence-based progress

Meaningful progress closes an acceptance criterion, reduces a real blocker, improves reliability, or produces inspectable evidence: tested integration, reproducible acquisition, measured diagnostics, relevant regression tests, exact-head CI, or verified operational artifacts.

Do not count repeated inspections, generic status prose, restated plans, TODO scaffolding, duplicate issues, tiny status-only commits, unrelated green tests, cache-save steps, or synthetic fixtures presented as empirical evidence as progress.

For long-running work, record measurable facts where available: throughput, latency, coverage, accepted/rejected records, retries/errors, cursor/checkpoint advancement, and artifact availability. Clearly distinguish measured values from unavailable telemetry.

## Gamma catalogue recovery

- Maintain at most one active scan for an equivalent catalogue/partition/checkpoint set. Before dispatch or rerun, inspect current runs and confirm no equivalent run is queued or active.
- While a scan is active, observe that exact run. Do not alter its timeout, schedule, concurrency, cache key, permissions, filters, response-size ceiling, or provenance rules to improve apparent throughput.
- On termination, inspect steps, logs, artifacts, and the checkpoint database. Verify SQLite integrity/foreign keys, all expected partitions, cursor continuity, page hashes/counts, typed identities, relationships, rejected-record accounting, conflicts/orphans, and explicit completion flags.
- If repeated recovery attempts make no measurable progress, stop repeating the same procedure. Identify the measured bottleneck and implement one narrowly scoped, regression-tested improvement where safe, or document the exact external boundary.
- Do not start downstream CLOB integration or paper exposure until the catalogue acceptance criteria in its active issue pass.

## Research continuity

- A blocked integration does not justify idle sessions. Continue independent work only where genuine, permitted public data and verified interfaces make it possible.
- Keep exploratory analysis, training, OOS validation, shadow evaluation, and forward-paper results distinct and separately persisted.
- Never invent observations, point-in-time availability, executable quotes, liquidity, fees, fills, market coverage, or performance. Synthetic data is for mechanics and regression tests only.
- Prefer one auditable vertical slice over broad disconnected scaffolding. Do not promote or claim empirical validity without genuine-data and OOS evidence.

## CI, commits, and repository memory

- Batch related source, tests, and necessary documentation into coherent commits. Do not create meaningless commits merely to trigger CI.
- Run focused tests for changed behavior, then compilation and the full suite when relevant. Verify CI against the exact resulting main SHA; an unrelated green run is not acceptance.
- Where appropriate, documentation-only changes should use lightweight documentation checks rather than repeatedly running the full Python suite. Full tests remain mandatory for source, test, dependency, build, and relevant workflow changes. Never use path filters to conceal failures.
- Update README only when verified implementation/operational status materially changes. Append SESSION_LOG at meaningful session boundaries, not after every inspection or tool call.
- Do not create a duplicate issue or successor handoff while an existing open issue owns the same objective.

## Durable handoff

At a meaningful stopping boundary, record exact branch/main SHA, bounded outcome and acceptance criteria, changed paths/commits, tests and CI actually run, workflow/artifact evidence, measured progress or unavailable metrics, remaining blockers/risks, and the next concrete action. Report only the highest proven completion level: specified, implemented, unit-tested, integrated, failure-tested, operationally verified, or complete.
