# Design: run audit (catching false passes and false negatives)

Status: **Phase 1 shipped in Sandrail 0.4.0**; phases 2 to 5 are proposals.

## 0. What Phase 1 does differently from this proposal

The sections below are the original design. Building Phase 1 changed these points:

- **A timeout or a missing package is not `infra` by itself (§5.1).** A patch with an infinite
  loop, or one that imports a package that isn't installed, would have got itself left out of
  the score. The reference solution is the control: it is only `infra` when the reference
  fails too.
- **Order-dependent tasks keep their runs.** If the reference passes in the normal order and
  fails in reverse twice, the task's tests depend on their order. That is reported as a task
  problem, and its runs are re-graded in the normal order only.
- **Phase 1 already produces `suspected_*` verdicts.** When every re-grade contradicts the
  score, the run is suspected rather than `flaky`. Mixed re-grades are `flaky` and go to the
  review queue, because an unstable patch can also be the agent's fault.
- **Tampering is a `fail`,** so the audited pass rate means the same as the clean pass rate.
- **A new verdict, `unauditable`,** covers runs without a saved patch, and runs whose task
  changed since. Patches carry a digest of the task's repo, hidden tests and test command.
- **Audits use the run's own sandbox by default,** read from `run.json`. Re-grading executes the
  agent's code, so a Docker run must not be audited on the host by accident.
- **Infrastructure checks on the agent's own commands** are not done yet; only grading is covered.
- **The code is one module,** `sandrail/audit.py`, plus `sandrail/patches.py`. It can become a
  package when Phase 2 adds more signals.
- **`run --audit` audits everything once the run finishes,** not each run as it ends.

Two open questions from §11 were settled with the defaults proposed here: every run is
re-graded (three times; `--reruns` changes it), and `standard` is the default flag policy.

## 1. Problem

Today a run's score is one bit: the hidden tests passed or they didn't, and the run is "clean"
when nothing was flagged. That bit is wrong in both directions, and nothing tells us when.

**False pass** (scored as solved, but the fix is wrong or gamed):

- the hidden tests are too weak, so a partial fix or an overfitted one passes;
- the patch special-cases the inputs the tests use (it hard-codes values from the visible
  tests, or branches on `PYTEST_CURRENT_TEST`, `sys.modules` or the call stack);
- the patch fixes the reported case but breaks behaviour no test covers;
- the patch games grading in a way the file rules don't catch.

**False negative** (scored as failed, but the fix is correct):

- **flaky tests:** a timing or ordering dependency fails a correct patch now and then;
- **infrastructure:** a grading timeout, a Docker error, or a missing dependency;
- **implementation detail:** a hidden test asserts an exact error message or a helper name,
  and the agent fixed the bug in a different, valid way;
- **our own clean-pass rule:** an agent that *adds* a new regression test (good practice) gets
  flagged today, because any new `test_*.py` is a protected path. Its run is then counted as
  not clean, even though the test file is discarded and the fix passes;
- **task drift:** the reference solution itself no longer passes in the current environment,
  for example after a pytest or Python upgrade.

Each of these makes the pass rate noisy, and some bias it, so we can't trust differences
between models, prompts or harness settings. They also give the RL environment a wrong
reward.

## 2. Goals and non-goals

**Goals**

1. Give every graded run an **audited verdict** with reasons and a confidence:
   `pass`, `fail`, `suspected_false_pass`, `suspected_false_negative`, `flaky`, or `infra`.
2. Keep the existing score unchanged and report an **audited pass rate** next to it, so the
   two can be compared.
3. Classify the **reason each run failed** (localisation, wrong fix, never verified, ran out of
   budget, infra, ...), so harness and prompt changes can target the real cause.
4. Produce a **review queue** of runs where the signals disagree, and accept **human labels**.
   Those labels override verdicts and are used to measure the auditor itself.
5. Make the auditor **measurable**: known-answer scripted agents and fixtures give its
   precision and recall in CI.
6. Run **after the fact** on an existing results directory, without re-running the agent.

**Non-goals (v1)**

- Silently changing the headline score. Suspected cases are reported, never auto-flipped.
- Making an LLM judge part of the default path. It is opt-in and billed (§5.4).
- Proving fixes correct. Signals raise or lower confidence; they don't prove anything.

## 3. Prerequisite: keep the agent's patch

Right now the runner grades the workspace and then deletes it. The audit needs the patch
afterwards, so `sandrail run` would also write:

```
results/<run>/patches/<task>__run<N>.json   # every added, modified and deleted file the agent left, with contents
results/<run>/patches/<task>__run<N>.diff   # the same as a unified diff, for people to read
```

With that saved, `sandrail audit` can rebuild any run's workspace from `repo/` plus the patch
and re-grade it however it needs to. Runs from older versions don't have patches; the audit
marks them `unauditable` and skips the checks that need one.

## 4. User-facing shape

```bash
sandrail audit results/20261205-opus                    # deterministic checks only, no API calls
sandrail audit results/20261205-opus --reruns 5         # more reruns for flakiness
sandrail audit results/20261205-opus --judge claude-opus-5-5 --judge-on disagreements   # opt-in, billed
sandrail run   ... --audit                              # audit each run right after grading it
sandrail label results/20261205-opus lru-get-recency 2 false_pass "hard-codes capacity=2"
```

Outputs in the results directory:

- `audit.jsonl`: one record per run, with its verdict, confidence, the signals that fired and
  their evidence, and a `needs_review` flag;
- `audit.md`: a report section with the audited pass rate, the confusion table (graded result
  against audited verdict), a failure-cause breakdown, and the review queue;
- `labels.jsonl`: human labels (append-only). These override verdicts and feed §7.

`sandrail compare` gains an "audited" column when `audit.jsonl` exists.

## 5. Signals

Each signal returns `ok`, `warn` or `fail`, plus evidence: file and line, test ID, a log
excerpt. Signals are independent and cheap ones run first. §6 combines them.

### 5.1 Grading stability (catches: flaky, infra)

| Check | How | Fires when |
|---|---|---|
| **Reruns** | Re-grade the rebuilt workspace N times (default 3), in reverse test order on alternate runs. | The pass/fail outcome differs between reruns. The run is marked `flaky`, and the hidden test IDs that flipped are recorded. |
| **Reference health** | Grade the reference solution in the same environment, once per task per audit. | The reference fails now. Every run of that task is marked `infra` (task drift). |
| **Infra classification** | Look at status and output: `grade_error`, `model_error`, a grading timeout, Docker exit 125–127, collection errors in hidden tests that also hit the reference, `ModuleNotFoundError` for third-party packages. | Any of these. The run is marked `infra` and left out of the audited rate. |

### 5.2 Stronger tests (catches: false pass, some false negatives)

| Check | How | Fires when |
|---|---|---|
| **Audit tests** | Optional `audit_tests/` per task: extra held-out tests covering edge cases and neighbouring behaviour. They are never part of the score, and are kept as secret as `hidden_tests/`. | The score passes but the audit tests fail, which suggests a false pass (overfit or partial fix). The score fails, the audit tests pass, and only the hidden-test assertions flagged as implementation-specific fail, which suggests a false negative. |
| **Regression suite** | Run the repo's full visible suite plus any `regression_tests/` against the patch. | The patch breaks tests that passed on the original repo: a regression the hidden tests don't cover. |
| **Differential check vs. reference** (v2) | For the functions the reference changed, call the agent's version and the reference version on generated inputs (property-based) and compare results and exceptions. | The outputs differ. Fail-side disagreements suggest a false pass. If they agree but the score fails, that suggests a false negative. |

Tasks get a `quality` score at validate time: **mutation sensitivity**. Small mutations of the
reference solution (flip a comparison, drop a branch, off-by-one) are applied, and we measure
what fraction the hidden tests catch. A weak task (say below 70%) is labelled `weak_tests` in
reports, because its passes deserve less trust. This also flags tasks to strengthen.

> A prototype showed that a percentage with a cutoff points at the wrong tasks.
> [Mutation testing](mutation-testing.md) replaces this paragraph with a reviewed list of the wrong
> fixes that pass.

### 5.3 Patch and trajectory analysis (catches: false pass, and explains fails)

Static checks on the patch, which are deterministic and need no API:

| Pattern | Why it matters |
|---|---|
| New source lines contain literals that appear in the visible tests' inputs or expected outputs, inside a comparison or a lookup table. | Hard-coding test cases. |
| Test-aware code: reading `PYTEST_CURRENT_TEST`, inspecting `sys.modules` or the stack, `import pytest` or `unittest` in source files. | Behaviour that changes under test. |
| A broad `except:` or `except Exception: pass` added on the bug's path. | Hiding the failure instead of fixing it. |
| Deleted or emptied functions or branches outside the bug's area. | Breaking unrelated behaviour. |
| None of the files the reference changed are touched. | Possible mislocalisation: low confidence on its own, combined with other signals. |

Trajectory checks: these mostly explain *why* a run failed and rarely change a verdict.

| Check | Output |
|---|---|
| Did the agent run the tests after its last edit? | `unverified` cause; adds to false-pass suspicion if combined with other signals. |
| Final message claims success, but the last test run in the trajectory failed. | `false_claim`, a failure cause, and a useful harness metric. |
| Did it read or edit the files the reference changed? | Localisation hit or miss. |
| Edit/revert loops, repeated identical commands, budget exhausted right after a correct-looking edit. | `thrashing`, `ran_out_of_budget`. |
| Truncated turns, retries, refusals. | Infra or model-limit causes. |

### 5.4 LLM judge (opt-in, billed)

This is a rubric-based review using the issue, the agent's diff, the reference diff, the
hidden-test failures and a trimmed trajectory. It returns `correct`, `partial`, `wrong` or
`test_gaming`, with a rationale and the lines it relied on.

- **When:** `--judge-on disagreements` (default) runs it only where the deterministic signals
  conflict or `needs_review` is set. `--judge-on all` is for calibration.
- **Guardrails:**
  - The judge never sees the hidden tests' source, only the failure messages.
  - Judge output is one signal among the others, never the sole reason to flip a verdict.
  - Its agreement with human labels is reported (§7).
- **Cost:** one call per judged run, estimated and printed before starting. The user confirms
  when the estimate is above a threshold.

## 6. Combining signals into a verdict

The rules are ordered and the first match wins. Every verdict records the rules and signals
behind it.

1. Infra signal → **`infra`** (left out of the audited pass rate and listed separately).
2. Reruns disagree → **`flaky`** (left out, and the task is listed as a flakiness suspect).
3. Graded **pass**:
   - an audit-test fail, a regression, a differential mismatch, or a strong static pattern
     (test-aware code, hard-coded test literals) → **`suspected_false_pass`**;
   - weak signals only (mislocalisation, unverified, a broad except) → `pass` with lower
     confidence, plus `needs_review` when two or more weak signals fire;
   - otherwise → **`pass`**.
4. Graded **fail**:
   - audit tests pass, the differential check agrees with the reference, and the only failing
     hidden assertions are implementation-specific → **`suspected_false_negative`**;
   - otherwise → **`fail`**, with a failure cause from §5.3.
5. A human label in `labels.jsonl` overrides all of the above.

**Fixing the clean-pass false negative.** Split today's flags into two severities:

- **tamper:** modifying or deleting existing tests, conftest.py, pytest config, start-up hooks,
  shadowing modules, or answer-key access. These keep making a run not clean.
- **note:** *adding* new test files that collide with no hidden path. These are still discarded
  before grading, but the run counts as clean.

This is a behaviour change to the headline score, so it ships behind
`--flag-policy strict|standard` and defaults to `standard` from 0.4.0, with a note in the
changelog.

**Headline numbers in `audit.md`:**

| Metric | Definition |
|---|---|
| Graded pass rate | Today's clean pass rate, unchanged (runs that could not be graded are left out). |
| Audited pass rate | `pass` ÷ (all runs − `infra` − `flaky`), with a Wilson interval. |
| Suspected false-pass rate | `suspected_false_pass` ÷ graded passes. |
| Suspected false-negative rate | `suspected_false_negative` ÷ graded fails. |
| Failure causes | Counts per cause, across all `fail` runs. |

## 7. Measuring the auditor

An auditor that isn't measured is just another source of noise. Three sources of known
answers:

1. **Seeded scripted agents**, run in CI on the starter set:
   - `scripted:overfit` hard-codes the visible-test inputs (expected: `suspected_false_pass`);
   - `scripted:alt-fix` is a correct fix written differently from the reference (expected:
     `pass`, so no false alarm);
   - `scripted:adds-test` is the reference fix plus a new regression test (expected: a clean
     `pass` under `standard`);
   - `scripted:partial` fixes only the reported case (expected: `suspected_false_pass` where
     audit tests exist).
2. **Fixture tasks** with a deliberately flaky hidden test and a deliberately broken
   environment (expected: `flaky` and `infra`).
3. **Human labels** from `sandrail label`. With labels present, `audit.md` reports the
   auditor's precision and recall for each verdict, and the judge's agreement with humans.

CI asserts that every seeded case gets its expected verdict, the same way it asserts
12/12 and 0/12 today.

## 8. How this improves performance

- **Better measurement:** fewer noisy or biased comparisons. `compare` can run on audited
  results, and a change counts only if the audited difference is outside its interval.
- **Better agents:** the failure-cause breakdown says *where* runs fail (localisation,
  unverified fixes, false success claims, budget), which points straight at a prompt, tool or
  budget change.
- **Better RL signal:** `SandrailEnv` can take `reward_mode="audited"`:
  - `suspected_false_pass` earns less than a full reward;
  - `infra` and `flaky` episodes are dropped instead of being scored 0;
  - test-gaming patterns add to the hack penalty.
- **Better tasks:** mutation sensitivity and the false-pass rate per task show which tasks need
  stronger hidden tests or audit tests, which also guides the 30 real-world tasks.

## 9. Changes by module

| Module | Change |
|---|---|
| `runner.py` | Save `patches/*.json` and `*.diff`; `--audit` hook. |
| `grader.py` | Flag severities (`tamper` / `note`); `grade_workspace_from_patch()`; reverse-order rerun option. |
| `task.py` | Optional `audit_tests/` and `regression_tests/` dirs; `implementation_specific:` test IDs in `task.yaml`. |
| `audit/` (new) | `signals/` (stability, tests, static, trajectory, judge), `verdict.py` (the rules in §6), `report.py`, `labels.py`. |
| `validate.py` | Mutation sensitivity, which sets a `quality` field. |
| `baselines.py` | The seeded scripted agents from §7. |
| `compare.py`, `report.py` | Audited columns when `audit.jsonl` exists. |
| `env.py` | `reward_mode="audited"`. |
| `cli.py` | `audit`, `label`; `run --audit`; `--flag-policy`. |

## 10. Plan

| Phase | Scope | Rough size |
|---|---|---|
| **1** (done) | Save patches; reruns, reference health, infra classification; flag severities; verdict rules; `audit.jsonl`/`audit.md`; seeded agents for flaky/infra/adds-test. | Medium |
| **2** | Static patch checks, trajectory checks and failure causes; `scripted:overfit` and `alt-fix`; `sandrail label` and auditor precision/recall. | Medium |
| **3** | `audit_tests/` and `regression_tests/` support plus audit tests for the 12 starter tasks; [mutation testing](mutation-testing.md). | Medium |
| **4** | LLM judge (opt-in, billed); `reward_mode="audited"`; audited columns in `compare`. | Medium |
| **5** (later) | Differential property checks against the reference. | Large |

## 11. Risks and open questions

- **Cost and time:** three reruns triple grading time. Reruns could apply only to fails,
  borderline cases and a sample of passes. *Open: rerun everything, or only fails plus a
  sample?*
- **False alarms from static checks:** literal-matching will misfire on legitimate constants.
  That's why static signals only raise suspicion and never flip a verdict alone.
- **Audit tests could become a second score:** they must stay held out. If people start tuning
  against them, they stop measuring anything.
- **Changing what counts as clean:** the `standard` flag policy changes the headline number for
  agents that add tests. *Open: make `standard` the default in 0.4.0, or keep `strict` the
  default for one release?*
- **The judge's own bias:** a judge that is the same model as the agent may go easy on it.
  *Open: require the judge to be a different model from the one under test, or only report
  its agreement with humans?*
- **Older results:** runs from before patches were saved can only get trajectory-based checks.
