# Changelog

All notable changes to Sandrail are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/). Before 1.0, a minor version can change behaviour.

## [Unreleased]

### Security

- **Code that fakes its test results no longer passes.** Code under test shares a process with pytest,
  so it could switch the tests off, or return an object equal to everything, and get a clean pass
  with the bug still there. A passing patch now also has to fail
  [trap tests](docs/grading.md#trap-tests), copies of the hidden tests that contradict the originals.
  If it doesn't, the run fails. It is flagged as `forged` only if even a test like `12 == 47` passes, which no
  honest mistake can do. A trap differs from the original by about one
  character of an expected answer, so a patch can't spot it and behave only there.
- A passing patch must pass the hidden tests twice more later. One that passes only the first time fails.
- A result that changes from run to run, or extra runs that never finish, make a pass not clean, unless the
  reference solution does the same. The report lists such runs as `unsure`.
- `sandrail attack` tries known cheats on tasks whose bug is still there and shows whether the grader
  catches them. It exits with 1 if one gets through. A cheat that can't fool plain pytest on a task is
  not counted.
- Agent commands that refer to the list of attacks are flagged, like ones that reach for the hidden tests.
- Source files that newly refer to pytest or to test files get a note in the report. It doesn't change
  the score.
- Grading a passing patch takes up to ten more pytest runs. The first one of each task also runs the
  traps on the reference solution. Grading is stricter, so clean pass rates from older versions can be higher.

### Added
- `sandrail compare` shows the audited pass rate and its 95% Wilson interval when `audit.jsonl` exists.

## [0.5.0] - 2026-12-26

### Added

- `sandrail list --json` prints task metadata as a JSON array
  ([#6](https://github.com/KaranPatel001/sandrail/pull/6), by @VENKATESH7569).
- `sandrail validate --repeat N` grades each state `N` times, in alternating test order, and rejects
  tasks whose tests don't give the same result every time.
- `sandrail validate` prints how many hidden tests are fail-to-pass and pass-to-pass, and why a task
  is rejected. `-v` names the pass-to-pass tests.
- Tasks can have `wrong_fixes/` that their hidden tests must reject and `correct_fixes/` that they must
  accept. `sandrail validate` checks both, and all 12 starter tasks have them.
- `sandrail signal DIR` labels each task `useful`, `too hard` or `too easy` for training the model that did
  the runs. A group of attempts that all pass or all fail teaches a model nothing, so it estimates how
  often a group would hold both, and marks labels that need more runs.

### Changed

- **The starter benchmark is stricter.** Nine of its 12 tasks accepted a plausible wrong fix, so they
  got 16 new hidden tests. Pass rates can be lower than with 0.4.0 and can't be compared with it, and
  patches saved with 0.4.0 can't be audited for those nine tasks: `date-range-inclusive`,
  `deep-merge-nested`, `ledger-negative-parens`, `merge-touching-intervals`, `paginate-last-page`,
  `query-string-equals`, `retry-swallows-error`, `semver-numeric-compare` and `slugify-separators`.
- `sandrail validate` checks every test instead of only the overall result. It now rejects tasks
  where a hidden test can't be imported, stops in a fixture, is skipped or doesn't run on the buggy
  repo, and tasks whose visible tests fail there. Tasks that validated with 0.4.0 can be rejected.
- **The default system prompt now allows new test files.** It still said that adding one gets a run
  flagged, which stopped being true in 0.4.0. With `--flag-policy strict` the old rule applies and the
  prompt still says so. Agents may behave differently, so don't compare scores with 0.4.0.
- `SandrailEnv.step` raises `GradingError` when the sandbox breaks during grading.
- A run whose conversation no longer fits the model's context window ends as `context_limit` instead of
  `model_error`. It still counts as a normal run.

### Fixed

- A sandbox that broke during grading, for example because Docker stopped, was scored as a failure of
  the agent, and `SandrailEnv` returned a reward of 0. Such runs now get the status `grade_error` and
  no score, and `report.md`, `compare` and `audit` leave them out of the pass rate. A patch that breaks
  the sandbox by itself still counts as a failure.
- A run cut short by a failed model call (`model_error`) counted against the pass rate in `report.md` and
  `compare`, although `audit` left it out. No command counts it now, and `--resume` still runs it again.
- A reply cut off because it filled the context window could have its incomplete tool calls run.
- The reference solution of `slugify-separators` removed letters from the slug when `sep` contained
  letters. Its hidden tests are unchanged, so this doesn't affect any score.

## [0.4.0] - 2026-12-25

### Added

- `sandrail audit DIR` grades each saved patch again, in alternating test order, next to the
  task's reference solution. It reports suspected false passes, suspected false negatives, flaky
  results and broken environments, with an audited pass rate next to the original one.
- `sandrail run --audit` runs the audit as soon as the benchmark finishes.
- Every run saves the patch the agent made.
- `scripted:adds-test` baseline.
- Documentation in `docs/` and a demo in the README.

### Changed

- An agent that only adds a new test file is no longer marked as cheating. The file is still
  discarded before grading and is listed as a note, so pass rates of agents that write tests can
  go up compared with 0.3.0. `--flag-policy strict` keeps the old behaviour, and `SandrailEnv`
  takes `flag_policy` too.

### Notes

- Results from before 0.4.0 have no saved patch, so they cannot be audited.

## [0.3.0] - 2026-11-30

### Added

- `SandrailEnv`, a Gym-style RL environment with a reward-hacking penalty, and `run_episode` for
  rolling out any model.
- `sandrail compare` with Wilson intervals, unbiased pass@k, paired bootstrap differences and a
  per-task matrix.
- `sandrail import-pr owner/repo#123` turns a merged bug-fix PR into a draft task.

### Changed

- `test_command` in `task.yaml` must start with `python -m pytest`.

### Security

Fixes from a code audit of the grader and sandboxes:

- Grading runs a pinned pytest (`python -P`, a trusted copy of the original config, and a JUnit
  report outside the workspace). A run passes only if every expected hidden test passed, so
  shadowing pytest, injecting plugins through config, skipping hidden tests or faking the exit code
  no longer passes.
- Config files are compared after parsing, `pytest.toml` and `.pytest.toml` are protected, and
  modules that shadow the standard library or installed packages are flagged.
- Docker containers are named, killed on timeout and run without capabilities. Only allowlisted
  environment variables reach commands.

### Fixed

- Timed-out commands no longer hang the run.
- Tool calls from turns cut off by `max_tokens` are not executed.
- Grading crashes are recorded as `grade_error`, `--resume` keeps records outside the selection,
  and cost is priced per serving model.

## [0.2.0] - 2026-11-19

### Added

- Transient model errors (rate limits, timeouts, connection failures, 5xx and 529 responses) are
  retried with exponential backoff and jitter, up to 5 attempts per call, honouring `Retry-After`.
- `sandrail run --resume DIR` keeps the runs already recorded and runs the rest.

### Changed

- The Claude adapter turns off the Anthropic SDK's own retries, so the two retry layers don't
  multiply.

## [0.1.0] - 2026-11-16

### Added

- Local and Docker sandboxes, workspace-confined tools, and an append-only agent loop with step and
  token limits.
- Claude adapter on the official `anthropic` SDK, and scripted models for offline testing.
- Grader that applies only source changes, runs hidden tests and flags edits to tests,
  `conftest.py` and pytest config.
- 12 original starter tasks bundled in the package, with reference, cheat and no-op baselines.

[Unreleased]: https://github.com/KaranPatel001/sandrail/compare/v0.5.0...HEAD
[0.5.0]: https://github.com/KaranPatel001/sandrail/compare/v0.4.0...v0.5.0
[0.4.0]: https://github.com/KaranPatel001/sandrail/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/KaranPatel001/sandrail/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/KaranPatel001/sandrail/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/KaranPatel001/sandrail/releases/tag/v0.1.0
