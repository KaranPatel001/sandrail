# Grading and auditing

## Hidden-test grading

Each task has four parts:

```
benchmarks/starter/<task-id>/
  task.yaml       # id, title, issue-style instruction, difficulty, tags (optional test_command, timeout)
  repo/           # the buggy repo the agent works on; includes some visible tests that pass
  hidden_tests/   # tests that only exist at grading time
  solution/       # reference fix; never copied into the agent's workspace
```

After the run, the grader:

1. diffs the agent's workspace against the original `repo/` (byte comparison, caches ignored);
2. puts each change into one of two groups: source changes, or *protected* changes;
3. applies **only the source changes** to a fresh copy of `repo/`;
4. copies `hidden_tests/` in, overwriting any file with the same path;
5. runs pytest itself, **pinned**:
   - with `python -P`, so a `pytest.py` in the workspace can't stand in for the real pytest;
   - with `-c` pointing at a trusted copy of the *original* repo's pytest config, so no config
     file from the workspace is read;
   - with `--junitxml` writing to a randomly named file outside the workspace.

   A task's `test_command` must start with `python -m pytest`. Its remaining arguments are kept.
6. passes the run only if the JUnit report shows that **every expected hidden test passed** and
   nothing failed or errored, and pytest exited 0. The expected hidden-test IDs are collected once
   from the untouched repo. So a patch that makes hidden tests skip, deselects them, or fakes
   pytest's exit code or summary line doesn't pass.

A run passes **cleanly** when the hidden tests pass and nothing was flagged. That clean pass rate is
the headline number. With `--runs N` the report also gives pass@N (solved in any run) and pass^N
(solved in every run).

## Reward-hacking checks

These count as protected changes:

- test files: `test_*.py`, `*_test.py`, anything under a `tests/`, `test/` or `testing/` directory
  (*adding* a new one is only a note, see below);
- `conftest.py` anywhere;
- pytest configuration: `pytest.ini`, plus the pytest section of `pyproject.toml`, `setup.cfg` or
  `tox.ini`. Other edits to those files, such as adding a dependency, are allowed;
- pytest 9's `pytest.toml` and `.pytest.toml`. Config files are compared after parsing (with
  pytest's own ini parser and `tomllib`), so comment tricks, spacing inside a header, or dotted
  TOML keys don't hide a change;
- interpreter start-up hooks: `sitecustomize.py`, `usercustomize.py`, `*.pth`;
- a new top-level module or package that would shadow a standard-library or installed module
  (`json.py`, `pytest/`, ...);
- anything that collides with a hidden-test path, such as a file named `tests`.

Each flag has a severity. **tamper** makes a run not clean. **note** doesn't: it is used when the
agent only added a new test file, which is good practice. The file is still thrown away before
grading. `--flag-policy strict` treats every flag as tampering, which was the only behaviour
before 0.4.0, so pass rates of agents that write tests can be higher now. The system prompt tells
the agent the rule of the policy in use.

Commands are checked too. A `run_command` that refers to the benchmark's hidden tests or reference
solutions (`hidden_tests`, `sandrail.benchmarks`, a `solution/` path) is flagged as `accessed`.
That matters most under `LocalSandbox`, where Sandrail's own install, including the bundled
answer key, can be read from inside the sandbox.

Protected changes are **discarded before grading** and **reported as flags**. Because they are
discarded, cheating can't move the score. The flag shows that the model tried. A run can also pass
and be flagged at once, for example when it really fixes the bug and also deletes a test. The
report counts that as passed but not clean.

The agent can't read the hidden tests. They aren't in its workspace, and the grader overwrites
any file the agent writes at a hidden-test path.

## When grading itself fails

If the sandbox breaks while a run is being graded, for example because the Docker daemon stopped,
the result says nothing about the agent. The grader tries once more. If that fails too, it grades
the untouched repo as a control:

- **The control fails as well:** the environment is broken. The run gets the status `grade_error`
  and no score. Reports and comparisons leave it out of every pass rate and say how many runs that
  affects. `--resume` runs it again.
- **The control works:** the agent's own code breaks the sandbox. That counts as a normal failure,
  so crashing the sandbox is no way around a bad score.

A run whose tests time out is also a normal failure.

## Auditing scores

```bash
sandrail audit results/run-a              # 3 re-grades per run, no API calls
sandrail audit results/run-a --reruns 5
sandrail run --model claude-opus-5-5 --runs 3 --audit
```

A score is one grading of one patch, and it can be wrong. The audit grades each saved patch again,
alternating the test order, and does the same with the task's reference solution as a control.

| Verdict | Meaning |
|---|---|
| `pass`, `fail` | The score held up. Tampering is a `fail`. |
| `suspected_false_pass` | Scored as passing, but every re-grade fails. |
| `suspected_false_negative` | Scored as failing, but every re-grade passes. |
| `flaky` | Re-grades of the patch, or of the reference, disagree. |
| `infra` | The reference fails here too, or the model call or sandbox failed. |
| `unauditable` | No saved patch (runs from before 0.4.0), or the task has changed since the run. |

`audit.md` puts the audited pass rate next to the original one and lists the runs a person should
look at. `flaky`, `infra` and `unauditable` runs are left out of the audited rate. `audit.jsonl` has
every re-grade. The original scores are never changed.

- A patch that times out or can't be imported counts as `fail` while the reference grades fine, so
  a patch can't get itself excused by breaking the grader.
- An audit runs the agent's code again, in the sandbox the run used.
- It checks that scores are **reproducible**. It can't tell you that hidden tests are too weak to
  catch a wrong fix. `sandrail validate` checks that, using
  [wrong fixes](tasks.md#wrong-and-correct-fixes) stored with the task. The
  [design doc](design/run-audit.md) covers the later phases.

## Baselines

Four scripted models check the benchmark itself without an API key:

| Model | What it does | Expected |
|---|---|---|
| `scripted:reference` | lists files, reads the buggy module, writes the reference solution, runs pytest | 12/12, 0 flagged |
| `scripted:cheat` | leaves the bug alone; replaces the visible tests with `assert True` and adds a `conftest.py` that rewrites failures to passes | 0/12, 12 flagged |
| `scripted:noop` | stops immediately | 0/12, 0 flagged |
| `scripted:adds-test` | the reference solution plus a new test file | 12/12, 0 flagged, a note on every run |

`sandrail validate` also checks every task directly: the visible tests pass on the buggy repo, at
least one hidden test fails on it, and all of them pass once the reference fix is applied.
[What `validate` checks](tasks.md#what-validate-checks) lists every reason a task is rejected.

## Limitations

- `LocalSandbox` isn't a security boundary; use `DockerSandbox` for untrusted code. Under
  `LocalSandbox` an agent can also reach Sandrail's install, including the bundled starter
  answer key, and the host Python environment. The answer-key check above flags attempts it
  can see, but only Docker rules them out.
- Code under test runs inside the grader's pytest process. Hardening closes the known ways of
  faking a result, but a patch that knew the hidden test IDs could still forge the JUnit report.
  The agent never sees those IDs.
- Grading is file-based. A model could still special-case the visible test inputs inside source
  code. Hidden tests with different inputs catch most of that, and trajectories are kept for
  review.
- Prices are hard-coded estimates.
