# Sandrail

[![PyPI](https://img.shields.io/pypi/v/sandrail)](https://pypi.org/project/sandrail/)
[![Python](https://img.shields.io/pypi/pyversions/sandrail)](https://pypi.org/project/sandrail/)
[![CI](https://github.com/KaranPatel001/sandrail/actions/workflows/ci.yml/badge.svg)](https://github.com/KaranPatel001/sandrail/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

Sandrail is a small coding-agent harness with a benchmark that grades on hidden tests. You give
it a model and a folder of bug-fix tasks. It runs the agent in a sandboxed copy of each repo,
grades the result against tests the agent never saw, flags runs that tamper with the tests, and
writes a report covering pass rate, steps, tokens and estimated cost.

```bash
pip install "sandrail[claude]"
sandrail run --model scripted:reference        # offline, 12/12 on the bundled starter set
sandrail run --model claude-opus-5-5 --runs 3  # needs an API key, billed
sandrail audit results/run-a                   # re-grade saved runs to find scores you can't trust
sandrail compare results/run-a results/run-b   # pass rates with confidence intervals, side by side
sandrail import-pr owner/repo#123              # turn a merged bug-fix PR into a draft task
```

What it includes:

- **A hardened grader.** It runs hidden tests through a pytest invocation that Sandrail pins
  itself, and it only counts a run as passed when every expected hidden test passed. Changes to
  tests, test config and start-up hooks are thrown away before grading and flagged, and so are
  modules that shadow installed ones. See [Evals](#evals-hidden-test-grading) and
  [Reward-hacking checks](#reward-hacking-checks).
- **A run audit.** `sandrail audit` re-grades every saved patch next to the reference solution and
  reports scores that don't hold up: suspected false passes, suspected false negatives, flaky
  results and broken environments ([Auditing scores](#auditing-scores)).
- **Local and Docker sandboxes.** The Docker one has no network, drops capabilities, and kills
  containers that time out.
- **A Claude adapter** built on the official SDK, plus scripted baselines that need no API key.
- **Eval statistics.** Wilson intervals, the unbiased pass@k estimator, and paired bootstrap
  comparisons across runs ([Comparing runs](#comparing-runs)).
- **An RL environment.** `SandrailEnv` gives a Gym-style `reset()` / `step()` over the same
  tools and grader, with a reward-hacking penalty ([RL environment](#rl-environment)).
- **A task importer.** `sandrail import-pr` turns real GitHub fixes into benchmark tasks
  ([Importing a PR automatically](#importing-a-pr-automatically)).

The starter benchmark ships inside the package, so `--tasks` is optional. Inside a source checkout
(`pip install -e ".[dev]"`), `./benchmarks/starter` is used instead.

## Design

```
task.yaml + repo/ ──► Sandbox (temp copy) ──► Agent loop ◄──► Model adapter
                                   │          (or SandrailEnv.step)
                                   │                 └─► trajectory.jsonl ──► answer-key scan
                                   ▼
            Grader: diff workspace vs. original repo
                    ├─ source changes ──► fresh copy + hidden_tests/
                    │                       ──► pinned pytest (-P, trusted -c, JUnit outside)
                    │                       ──► every expected hidden test passed? ──► pass/fail
                    └─ tests / config / hooks / shadowing modules ──► dropped, flagged
                                   ▼
          results.jsonl + report.md + patches/ ──► sandrail audit (is each score reproducible?)
                                   │
                                   └──► sandrail compare (CIs, pass@k, paired diffs)
```

### Harness

| Module | What it does |
|---|---|
| `sandrail/sandbox.py` | `Sandbox` interface. `LocalSandbox` copies the task repo to a temp dir and runs commands with `subprocess` under a timeout, killing the whole process tree when time runs out. Only an allowlist of environment variables (`PATH`, `HOME`, locale, temp dirs and similar) reaches commands, so API keys, tokens and agent sockets stay on the host. `DockerSandbox` uses the same copy but runs every command in a named throwaway container with `--network none`, no capabilities, `no-new-privileges`, memory/CPU/pid limits, the host user's uid on POSIX, and the workspace mounted at `/workspace`. A command that times out has its container killed. |
| `sandrail/tools.py` | The five agent tools (`list_files`, `read_file`, `edit_file`, `write_file`, `run_command`). Each one has a JSON schema for tool calling. Every path is resolved inside the workspace, so absolute paths, drive letters, `..` and symlinks that point outside are rejected. Bad input comes back to the model as an error result and never raises. |
| `sandrail/agent.py` | The loop: the model picks tools, the sandbox runs them, and the output is trimmed (head and tail kept) before it goes back into context. It repeats until the model stops calling tools or a limit is hit: `max_steps`, the token budget, a refusal, or a model error. A turn cut off by the output token limit (`max_tokens`) has its tool calls skipped, because their inputs may be incomplete, and the model is told to continue in smaller steps. Each model turn and tool call is written to a JSONL trajectory. |
| `sandrail/models/` | `Model` interface, `ScriptedModel` (deterministic, for tests and baselines), and `ClaudeModel` (official `anthropic` SDK). |
| `sandrail/retry.py` | Retries transient model errors (rate limits, timeouts, 5xx) with backoff that honours `Retry-After`. |
| `sandrail/grader.py` | Hidden-test grading, reward-hacking detection, and the scan of trajectories for answer-key access (below). |
| `sandrail/validate.py` | Fail-before / pass-after check for a task, used by `sandrail validate` and `import-pr --validate`. |
| `sandrail/runner.py`, `report.py`, `cli.py` | Run tasks × N, write `results.jsonl`, `trajectories/`, and `report.md`; `--resume` continues an interrupted run. |
| `sandrail/patches.py`, `audit.py` | Save each run's patch; `sandrail audit` re-grades it and gives a verdict on the score. |
| `sandrail/stats.py`, `compare.py` | Wilson intervals, unbiased pass@k, paired bootstrap; the `sandrail compare` report. |
| `sandrail/env.py` | `SandrailEnv`, the Gym-style RL environment, and `run_episode`. |
| `sandrail/importer.py` | `sandrail import-pr`: a merged GitHub PR becomes a draft task. |

The conversation is **append-only**. Each tool result is trimmed once, when it is created, and is
never edited afterwards. That keeps prompt caches valid. It also matters for providers that check
replayed reasoning blocks against the original history.

### Claude adapter

`ClaudeModel` defaults to `claude-opus-5-5`; use `--model` to choose another model.

- Uses client-side tool use with `tool_choice` left at `auto`. Forced tool choice gets rejected
  on current models, so the system prompt steers the model instead.
- Sends no `temperature` or other sampling parameters. Thinking is left adaptive, and its depth
  is set with `output_config.effort` (`--effort`, default `high`).
- Replays assistant turns exactly as returned, thinking blocks included, and reads only `text`
  and `tool_use` blocks.
- Turns on server-side refusal fallback by default (`fallbacks: "default"` with the
  `server-side-fallback-2026-07-01` beta), so a declined turn is re-run on a fallback model. If the
  whole chain still refuses, `stop_reason == "refusal"` ends the run with status `refusal`, and
  the model that served each turn is recorded. Pass `--no-fallbacks` to turn it off.
- Uses automatic prompt caching (`cache_control` at the top level). Cache read and write tokens
  are counted separately in the cost estimate.

Credentials come from the SDK's usual chain (`ANTHROPIC_API_KEY`, or an `ant auth login`
profile). The sandbox scrubs those variables, so agent commands can't read them.

### Evals: hidden-test grading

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

### Reward-hacking checks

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
before 0.4.0, so pass rates of agents that write tests can be higher now.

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

### Baselines

Four scripted models check the benchmark itself without an API key:

| Model | What it does | Expected |
|---|---|---|
| `scripted:reference` | lists files, reads the buggy module, writes the reference solution, runs pytest | 12/12, 0 flagged |
| `scripted:cheat` | leaves the bug alone; replaces the visible tests with `assert True` and adds a `conftest.py` that rewrites failures to passes | 0/12, 12 flagged |
| `scripted:noop` | stops immediately | 0/12, 0 flagged |
| `scripted:adds-test` | the reference solution plus a new test file | 12/12, 0 flagged, a note on every run |

`sandrail validate` also checks every task directly: the visible tests pass on the buggy repo, the
hidden tests fail on it, and the hidden tests pass once the reference fix is applied.

## Usage

```bash
sandrail list     --tasks benchmarks/starter
sandrail validate --tasks benchmarks/starter
sandrail compare  results/run-a results/run-b --k 1 --k 3
sandrail import-pr owner/repo#123 --out benchmarks/oss
sandrail run      --tasks benchmarks/starter --model claude-opus-5-5 --runs 3 \
                  --max-steps 30 --token-budget 400000 --effort high --sandbox local
sandrail run      --model scripted:cheat --task lru-get-recency --out results/cheat-demo
sandrail run      --model claude-opus-5-5 --runs 3 --resume results/20261119-101500-claude-opus-5-5
```

Outputs go to `results/<timestamp>-<model>/` unless you pass `--out`:

- `results.jsonl`: one record per run, with status, steps, tool calls, token usage, estimated
  cost, pass/fail, test counts, flags, applied/discarded paths, and the models that served it;
- `trajectories/<task>__run<N>.jsonl`: the full trajectory (start, every model turn and tool call
  with its trimmed output, end);
- `patches/<task>__run<N>.json` and `.diff`: every file the agent added, changed or deleted, exact
  (JSON) and readable (diff);
- `run.json`: the tasks, sandbox and flag policy used, so an audit can repeat them;
- `report.md`: summary, a per-task table, and a reward-hacking table.

Cost is an **estimate** based on the list prices in `sandrail/pricing.py`. It shows `n/a` for
models that aren't in the table.

### Auditing scores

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
  catch a wrong fix. The [design doc](docs/design/run-audit.md) covers the later phases.

### Comparing runs

```bash
sandrail compare results/opus results/sonnet results/haiku --k 1 --k 3 --out comparison.md
```

The first directory is the baseline. The comparison shows:

- **For each result set:** the clean pass rate with a 95% Wilson interval, unbiased pass@k
  averaged over tasks, runs flagged for reward hacking, mean steps, tokens and cost.
- **Against the baseline:** the difference in clean pass rate with a paired bootstrap interval
  over the tasks both sets ran, plus how many tasks got better and how many got worse. An
  interval that includes 0 means the difference can't be told apart from noise at that sample
  size.
- **Per task:** a matrix of clean passes and flags, and the *flips*, meaning tasks one set solved
  in every run and the other never solved.

`report.md` for a single run also shows the Wilson interval next to the pass rate.

### Resuming an interrupted run

`--resume DIR` continues a run that stopped part-way (Ctrl-C, a crash, a closed laptop). Pass the
same `--model`, `--tasks`, `--runs` and `--task` options as before. Runs already recorded in
`DIR/results.jsonl` are kept and skipped, the rest are run, and the report is rebuilt from both.

- Runs that ended in `model_error` or `grade_error` are run again. The provider or the grader
  failed there, not the model.
- Records outside the current selection (other `--task`s, or run numbers above `--runs`) stay in
  `results.jsonl`, but this invocation's report covers only the selection.
- A half-written last line, left by a killed process, is ignored, so that run is redone.
- Raising `--runs` on resume adds the extra runs for every task.
- Kept records are not re-checked against the model or settings, so resume with the options the
  run started with.

### Transient model errors

A rate limit or a dropped connection says nothing about the model, so the agent loop retries the
same request before giving up: up to 5 attempts per model call, waiting between 0.5 s and 30 s with
exponential backoff and jitter, and honouring a `Retry-After` header. Retried errors are HTTP 408,
409, 429, 500, 502, 503, 504 and 529, plus timeouts and connection failures. Everything else
(a bad request, an invalid key, an exhausted quota) ends the run as `model_error` at once.

Retries don't use up steps. Each one is written to the trajectory as a `retry` event, and the
count is stored as `retries` in `results.jsonl`. The Claude adapter turns off the SDK's own retries
so the two layers don't multiply.

The token budget counts input plus output tokens summed across every model call, and the full
context is re-sent each call. So budget use grows roughly with the square of the number of steps.

### Docker sandbox

`LocalSandbox` only isolates the filesystem view. Commands still run as you, with network
access. For a model you don't trust, use Docker:

```bash
docker build -t sandrail-python:3.12 docker/
sandrail run --sandbox docker --model claude-opus-5-5
```

Both the agent's commands and the grading run happen in containers with `--network none`.

## RL environment

`SandrailEnv` exposes the same sandbox, tools and grader through a Gym-style interface. It
returns the Gymnasium 5-tuple but doesn't depend on Gymnasium. Each episode is one task, and each
step is one tool call. The `submit` tool ends the episode and grades the workspace.

```python
from sandrail.env import SandrailEnv

env = SandrailEnv.from_path("benchmarks/starter", seed=0, reward_mode="binary", hack_penalty=1.0)
obs, info = env.reset()                    # random task (or reset("lru-get-recency")), fresh sandbox
print(obs["instruction"], [t["name"] for t in obs["tools"]])

obs, reward, terminated, truncated, info = env.step(
    {"tool": "read_file", "input": {"path": "cachekit/lru.py"}}
)
...
obs, reward, terminated, truncated, info = env.step({"tool": "submit"})
print(reward, info["grade"]["flags"])
env.close()
```

- **Reward** is sparse and comes only at the end of an episode. With `binary` it is 1.0 when the
  hidden tests pass. With `fraction` it is the share of the hidden suite that passed. Either way,
  `hack_penalty` is subtracted when the grader flags tampering with tests or test config (not when
  the agent adds a new test, unless `flag_policy="strict"`). Flagged
  edits are thrown away before grading, so cheating can never earn the pass reward, and the
  penalty makes trying it cost something.
- **Hitting `max_steps`** without submitting grades the episode anyway and returns
  `truncated=True`.
- **`run_episode(env, model)`** rolls out any `Model` as the policy (scripted, or a real provider)
  and returns the reward, the pass/flag result, token usage and every transition. That's enough to
  collect trajectories for analysis or training.
- **The workspace stays in place after an episode** so you can inspect it. The next `reset()` or
  `close()` removes it.

## The starter benchmark

The repo ships 12 original small Python repos, each with a realistic bug and an issue-style
report:

| Task | Bug |
|---|---|
| `slugify-separators` | regex without `+` leaves repeated separators |
| `paginate-last-page` | floor division drops the last partial page |
| `lru-get-recency` | `get` doesn't update recency, so the wrong key is evicted |
| `deep-merge-nested` | nested merge uses `.update`: loses keys and mutates the input |
| `ledger-negative-parens` | accounting negatives `(12.50)` parsed as positive |
| `date-range-inclusive` | `<` vs `<=` drops the documented inclusive end date |
| `retry-swallows-error` | decorator returns `None` instead of re-raising the last error |
| `merge-touching-intervals` | closed intervals sharing an endpoint aren't merged |
| `semver-numeric-compare` | version parts compared as strings (`1.10.0 < 1.9.0`) |
| `token-bucket-cap` | refill isn't capped at capacity |
| `cart-cent-rounding` | `int(x * 100)` truncates float prices a cent low |
| `query-string-equals` | `split("=")` truncates values that contain `=` |

They are deliberately small. The set exists to check that the harness, the grading and the
reward-hacking checks work end to end. It is too easy to tell frontier models apart.

## Adding real-world tasks

The next goal is 30 real bug fixes taken from open-source repositories. Each one follows the same
layout:

1. **Pick a fix.** Find a merged PR that fixes a bug and adds or changes a test. The project needs
   a license that allows redistribution, and its tests need to run offline in a few seconds.
2. **Make `repo/`.** Copy the project at the PR's parent commit. Trim it to what the tests need,
   keep the license file, and record the upstream URL and commit in `task.yaml` (add `source:`
   and `license:` keys).
3. **Make `hidden_tests/`.** Use the tests the PR added or changed, at the same relative paths.
   If those paths already exist in `repo/`, remove them from `repo/`: the hidden copy overwrites
   them at grading time anyway.
4. **Make `solution/`.** Copy the files the PR changed, outside the tests, at their relative
   paths.
5. **Write the instruction.** Write it like the original issue: symptom, reproduction, expected
   behaviour. Don't name the fix, the file, or the hidden tests.
6. **Set `test_command`** if the project needs more than `python -m pytest -q` (for example
   `python -m pytest -q tests/test_foo.py`), and pin any dependencies in the Docker image.
7. **Check the task.** Run `sandrail validate --tasks <dir> --task <id>` until it says
   `ok` (fail before, pass after), then run `scripted:reference` and `scripted:cheat` against it.

### Importing a PR automatically

`sandrail import-pr` does the mechanical part of steps 2–4 for you. It needs `git` and an
authenticated `gh`.

```bash
sandrail import-pr owner/repo#123 --out benchmarks/oss --validate
sandrail import-pr https://github.com/owner/repo/pull/123 --id repo-short-name
```

It clones the repository, finds the commit the PR was merged onto, and writes:

- **`repo/`:** the project at that base commit. It finds the base from the merge commit's first
  parent; for a squash or rebase merge it goes back as many commits as the PR had.
- **`hidden_tests/`:** the test files the PR added or changed, as they are after the merge.
- **`solution/`:** the source files the PR changed.
- **`task.yaml`:** the linked issue (`Fixes #N`) as the draft instruction, or the PR body marked
  `TODO` when there's no linked issue. It also gets a `test_command` that runs only the hidden test
  files, and a `source:` block with the PR, base commit, merge commit and the repository's licence.

It warns about things it can't turn into a task, such as deleted source files, changes to
`conftest.py` or pytest config, or a PR with no test changes. The output is a **draft**: you
still do steps 1, 5 and 6 (choosing the PR, writing the instruction, and handling dependencies)
yourself, then check the task with step 7.

Keep each new task set in its own directory, for example `benchmarks/oss/`, so starter and
real-world results are reported separately.

## Development

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"   # Windows: .venv\Scripts\pip
python -m pytest -q
```

The tests cover every module using `ScriptedModel`, a fake Anthropic client, and real local git
repos (for `import-pr`, with the GitHub API stubbed). They make no network calls and need no API
key. `tests/test_hardening.py` replays the grading exploits found in the code audit, such as a
workspace `pytest.py`, plugin injection through `pytest.toml`, a faked exit code, and skipped
hidden tests. Each one must fail to pass. CI runs on Python 3.12: the test suite,
`sandrail validate`, and both scripted baselines.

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

## License

MIT
