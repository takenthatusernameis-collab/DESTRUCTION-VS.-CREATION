# Execution Efficiency Contract

This document supplements `MASTER_PROMPT.md` and the domain specification in `prompt.md`. `MASTER_PROMPT.md` controls invocation and execution behavior; `prompt.md` defines the mission, data, safety, architecture and paper-only boundaries. This contract governs recurring-session efficiency.

## GitHub invocation cadence and single-flight execution

- Repository workflow triggers, schedules, concurrency and permissions are defined by the reviewed GitHub Actions configuration and the current user authorization. This document does not authorize changing them.
- A delivered GitHub-triggered invocation is one bounded work opportunity, not a deadline to interrupt work. Follow the single-flight and skip-busy behavior defined by the workflow and `MASTER_PROMPT.md`; never queue or replay missed opportunities.
- Treat each delivered link as one bounded invocation. Never start a duplicate workflow, scan, agent, or task because another invocation arrived.
- Do not allow parallel workers to mutate the same branch, files, database, checkpoint, issue, or paper-account state. Preserve existing locks, concurrency, idempotency, and fail-closed behavior.

## Session startup

1. Reconcile current main SHA, README status, latest handoff, highest-priority open issue, relevant source/tests/workflows, and live workflow state.
2. Inspect active/queued runs before dispatch or rerun. If an equivalent run is active, follow that exact run; do not create a duplicate.
3. Reuse current verified evidence. Do not repeatedly reread the entire repository or prompt without a material reason.
4. Choose one primary bounded outcome with explicit acceptance criteria and a concrete verification method. Planning must lead to implementation or a useful diagnostic in the same invocation.
5. Resolve routine unknowns autonomously from existing evidence and conservative defaults. Ask the user only for essential facts or new permissions they alone can provide; complete independent work before asking.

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

- Batch related source, tests, and necessary documentation into coherent commits. Commit count is not a goal; read-only work needs no commit. Do not create cosmetic, status-only or meaningless commits merely to satisfy a session gate or trigger CI.
- Run focused tests for changed behavior, then compilation and the full suite when relevant. Verify CI against the exact resulting main SHA; an unrelated green run is not acceptance.
- Where appropriate, documentation-only changes should use lightweight documentation checks rather than repeatedly running the full Python suite. Full tests remain mandatory for source, test, dependency, build, and relevant workflow changes. Never use path filters to conceal failures.
- Update README only when verified implementation/operational status materially changes. Append SESSION_LOG at meaningful session boundaries, not after every inspection or tool call.
- Do not create a duplicate issue or successor handoff while an existing open issue owns the same objective.

## Durable handoff

At a meaningful stopping boundary, record exact branch/main SHA, bounded outcome and acceptance criteria, changed paths/commits, tests and CI actually run, workflow/artifact evidence, measured progress or unavailable metrics, remaining blockers/risks, and the next concrete action. Report only the highest proven completion level: specified, implemented, unit-tested, integrated, failure-tested, operationally verified, or complete.


## Execution-claim event lookup indexes

- `execution_events(execution_id, sequence)` supports ordered per-execution history scans and latest/predecessor event lookups.
- `execution_events(execution_id, event_type, sequence)` supports locating the original `RECOVERED` event without scanning unrelated event types.
- `execution_events(execution_id, operation_id, event_type)` supports paired recovery-event lookups.
- These indexes are created idempotently during `ExecutionLedger` initialization. The query-plan regression uses `EXPLAIN QUERY PLAN` to verify that latest, predecessor, recovery-origin and recovery-pair lookups use the intended indexes after fresh initialization and index recreation.
- Current-projection `get()` validates the latest event and its immediate predecessor's immutable request hash, plus the original recovery origin where applicable. These are bounded indexed lookups, not a full-history scan. `events()` remains the complete historical audit and is linear in the selected execution's event count.
- Do not move full-history validation into every `get()` or heartbeat without measured evidence: O(N) validation per transition can produce O(N²) cumulative work for a long-lived execution. Benchmark representative histories before considering a verified-prefix checkpoint; never weaken receipt validation silently.
