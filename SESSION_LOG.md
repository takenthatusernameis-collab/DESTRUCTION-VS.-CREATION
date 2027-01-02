

## 2027-01-02 17:50 UTC — Research observation iterator budget hardened and merged

- **Verified defect:** `_bounded_observation_snapshot()` repeatedly read the mutable module-level `MAX_RESEARCH_OBSERVATIONS` after invoking caller-controlled `__iter__` / `__next__` callbacks. An adversarial iterator could raise the global ceiling and extend consumption. The callback boundary also dynamically resolved `ResearchValidationError`, allowing an iterable to replace the normalized exception type before an iteration failure.
- **Implementation:** PR [#794](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/pull/794) pins both the observation budget and exception class before iterator callbacks; all loop/diagnostic/error paths use those captured references. Added regressions for budget expansion and exception-class replacement.
- **Merge:** squash-merged normally to main as `5731fdb9c5f11f3851891f89051d50ca7a682be8734ef6c20f30d5597135198a`. Changed only `paper_factory/research.py` and `tests/test_research.py`; no scanner-watched paths, workflow controls, source data, checkpoints, ledgers or paper positions changed.
- **PR CI:** Foundation run [#53333826882](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53333826882) completed successfully on PR merge candidate `84fe2ccd1cfda5961c5172830f0a452bd630c7a907df7bb64cd33c34da7a1a06`; source/test compilation passed and all **1,123 tests** passed.
- **Exact-main CI:** Foundation run [#53334505773](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53334505773) was observed in progress on exact main SHA `5731fdb9c5f11f3851891f89051d50ca7a682be8734ef6c20f30d5597135198a`; compilation passed and the unit-test step was still running at the last observation. No exact-main pass is claimed here. Local tests were not run.
- **Gamma single-flight:** run [#53330364009](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53330364009) remained API-reported in progress at scan step 7. This change did not touch scanner-watched paths or alter that run. No ingestion dispatch, rerun or cancellation occurred.
- **Disposition:** the research iterator resource-boundary fix is merged and PR merge-candidate CI-verified. Confirm exact-main Foundation CI terminal success/failure before treating main verification as complete. Gamma catalogue acceptance remains NOT_ESTABLISHED; issue #11 retains ownership of recovery. CLOB integration and paper exposure remain disabled.


## 2027-01-02 17:51 UTC — Exact-main CI correction for research iterator budget

- **Correction to the 17:50 handoff:** Foundation run [#53334505773](https://github.com/takenthatusernameis-collab/DESTRUCTION-VS.-CREATION/actions/runs/53334505773) subsequently completed successfully on exact resulting code commit `5731fdb9c5f11f3851891f89051d50ca7a682be8734ef6c20f30d5597135198a`. Source/test compilation passed and the full suite passed: **1,123 tests in 36.029 seconds**. The earlier in-progress statement was accurate at its observation time but is now superseded by this terminal result.
- The current main head at this correction is `6660d508ba515e2c17028fcb73c8364ab56a55955e2f70a7d7e2ff6f5a0fe32c`, which adds only the preceding append-only session handoff. No new code/test changes followed the exact-main CI-tested commit.
