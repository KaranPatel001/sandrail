# Usage

The starter benchmark ships inside the package, so `--tasks` is optional. Inside a source checkout
(`pip install -e ".[dev]"`), `./benchmarks/starter` is used instead.

## List tasks for a script

`sandrail list --json` prints a JSON array in the same order as the table. Each object has
`id`, `title`, `difficulty` and `tags` (a list of strings). For example, to print the IDs of
starter tasks tagged `parsing` from a source checkout:

```bash
sandrail list --tasks benchmarks/starter --json > tasks.json
```

```python
import json

with open("tasks.json", encoding="utf-8") as f:
    for task in json.load(f):
        if "parsing" in task["tags"]:
            print(task["id"])
```

## Commands and outputs

```bash
sandrail list     --tasks benchmarks/starter
sandrail validate --tasks benchmarks/starter --repeat 3 -v
sandrail compare  results/run-a results/run-b --k 1 --k 3
sandrail signal   results/run-a --group 8
sandrail import-pr owner/repo#123 --out benchmarks/oss
sandrail run      --tasks benchmarks/starter --model claude-opus-5-5 --runs 3 \
                  --max-steps 30 --token-budget 400000 --effort high --sandbox local
sandrail run      --model scripted:cheat --task lru-get-recency --out results/cheat-demo
sandrail run      --model claude-opus-5-5 --runs 3 --resume results/20261119-101500-claude-opus-5-5
sandrail run      --model claude-opus-5-5 --runs 3 --jobs 4
```

Outputs go to `results/<timestamp>-<model>/` unless you pass `--out`:

- `results.jsonl`: one record per run, with status, steps, tool calls, token usage, estimated
  cost, pass/fail, test counts, flags, applied/discarded paths, and the models that served it;
- `trajectories/<task>__run<N>.jsonl`: the full trajectory (start, every model turn and tool call
  with its trimmed output, end);
- `patches/<task>__run<N>.json` and `.diff`: every file the agent added, changed or deleted, exact
  (JSON) and readable (diff);
- `run.json`: the tasks, sandbox, flag policy and `--jobs` used, so an audit can repeat them;
- `report.md`: summary, a per-task table, and a reward-hacking table.

Cost is an **estimate** based on the list prices in `sandrail/pricing.py`. It shows `n/a` for
models that aren't in the table.

## Runs without a score

Some runs end for a reason that says nothing about the model. `report.md`, `compare`, `audit` and
`signal` leave them out of every rate and say how many there were:

- **`model_error`:** a model call failed and [retrying](architecture.md#transient-model-errors) didn't
  help. The run is left out even if its patch passes, because keeping only the lucky ones would raise
  the pass rate.
- **`grade_error`:** [grading itself failed](grading.md#when-grading-itself-fails).

Run them again with `--resume` before you compare models. Long runs make more model calls, so they are
more likely to be cut short, and leaving them out can make the pass rate look better than it is.

Every other status is scored, including `max_steps`, `token_budget`, `refusal` and `context_limit` (the
conversation no longer fit the model's context window). Those are limits of the model or the settings
you chose.

## Comparing runs

```bash
sandrail compare results/opus results/sonnet results/haiku --k 1 --k 3 --out comparison.md
```

The first directory is the baseline. The comparison shows:

- **For each result set:** the clean pass rate with a 95% Wilson interval, unbiased pass@k
  averaged over tasks, runs flagged for reward hacking, mean steps, tokens and cost. When a
  directory has an `audit.jsonl`, the audited pass rate and its 95% Wilson interval are also shown;
  otherwise the audited column is `n/a`. The audited rate excludes `flaky`, `infra` and `unauditable`
  verdicts. Re-run `sandrail audit` after changing the results to refresh that snapshot.
- **Against the baseline:** the difference in clean pass rate with a paired bootstrap interval
  over the tasks both sets ran, plus how many tasks got better and how many got worse. An
  interval that includes 0 means the difference can't be told apart from noise at that sample
  size.
- **Per task:** a matrix of clean passes and flags, and the *flips*, meaning tasks one set solved
  in every run and the other never solved.

`report.md` for a single run also shows the Wilson interval next to the pass rate.

## Choosing tasks to train on

```bash
sandrail run    --model claude-opus-5-5 --runs 8 --out results/opus
sandrail signal results/opus --group 8
```

RL methods such as GRPO score each attempt against the average of its group. When every attempt at a
task fails, or every one passes, the group teaches the model nothing
([DAPO](https://arxiv.org/abs/2503.14476) drops such groups for that reason). `sandrail signal` reads
runs you already have and estimates how often a group would hold both a pass and a fail:

| Solve rate | 0% | 5% | 10% | 25% | 50% | 75% | 90% | 95% | 100% |
|---|---|---|---|---|---|---|---|---|---|
| Useful groups of 8 | 0% | 34% | 57% | 90% | 99% | 90% | 57% | 34% | 0% |

Each task gets a label: `useful` when at least half of its groups should hold both (`--min-useful`
changes that share), otherwise `too hard` or `too easy`. The report looks like this (made-up results):

| Task | Label | Passed | Solve rate (95% interval) | Useful groups (range) | Failed at a limit |
|---|---|---|---|---|---|
| `task-a` | useful | 3/8 | 38% (14% to 69%) | 98% (69% to 99%) | - |
| `task-b` | useful? | 1/8 | 12% (2% to 47%) | 66% (17% to 99%) | 2 |
| `task-c` | too hard? | 0/8 | 0% (0% to 32%) | 0% (0% to 96%) | 5 |

- **A `?` means a best guess.** Eight failures in a row also fit a task the model solves 32% of the time.
  With groups of 8 it takes 43 runs that all fail to be sure a task is too hard. To add runs, repeat the
  `run` command with a higher `--runs` and `--resume results/opus`.
- **The labels belong to the model that did the runs.** Use the model you want to train, with the same
  step and token limits. A task that is too hard for one model can be useful for another.
- **"Failed at a limit"** counts failed runs that ran out of steps or tokens. Such a task may only need
  a higher limit.
- **A pass is a clean pass,** as in `report.md`. [Runs without a score](#runs-without-a-score) are left out.
- `--json` prints the same data for scripts, and `--out FILE` writes it to a file.

`useful` means a task gives the model something to compare. It doesn't show that training on it makes
the model better; only a training run can.

## Resuming an interrupted run

`--resume DIR` continues a run that stopped part-way (Ctrl-C, a crash, a closed laptop). Pass the
same `--model`, `--tasks`, `--runs` and `--task` options as before. Runs already recorded in
`DIR/results.jsonl` are kept and skipped, the rest are run, and the report is rebuilt from both.

- [Runs without a score](#runs-without-a-score) are run again.
- Records outside the current selection (other `--task`s, or run numbers above `--runs`) stay in
  `results.jsonl`, but this invocation's report covers only the selection.
- A half-written last line, left by a killed process, is ignored, so that run is redone.
- Raising `--runs` on resume adds the extra runs for every task.
- Kept records are not re-checked against the model or settings, so resume with the options the
  run started with.

## Running several tasks at once

```bash
sandrail run    --model claude-opus-5-5 --runs 3 --jobs 4
sandrail run    --model claude-opus-5-5 --runs 3 --jobs 4 --sandbox docker
```

`--jobs N` works on up to `N` tasks at once. The default is 1. What overlaps depends on the sandbox:

- **Without Docker, only waiting for the model overlaps.** Tasks share your computer, so two test runs at
  the same time could fight over a port, a file or the processor, and an honest fix would fail. Commands
  therefore take turns, and a command's time limit starts when its turn comes. One stuck command makes
  the others wait, up to its time limit.
- **With `--sandbox docker`, whole tasks run side by side.** Each container has its own files and network.

Sandrail uses fewer jobs than you asked for when there aren't enough processor cores, or when Docker
doesn't have 1 GB of memory for each container. More would make slow but correct fixes time out.

`results.jsonl` lists runs in the order they finish; `report.md` keeps the task order. A run's `duration`
leaves out waiting for a turn. More jobs also spend money faster and reach the provider's rate limits sooner.

Without Docker, some things are still shared:

- A server that one agent leaves running keeps its port until that agent is done, so it can disturb the
  tests of another task. When an agent is done, Sandrail stops what it left running. On Linux and macOS, a
  program that moved itself to a new session (`setsid`) is missed.
- Each task has its own temp folder, but a program can ignore it and write to a fixed path such as `/tmp/x`.
- Two `sandrail` commands started separately don't take turns with each other.

If your tasks use ports or fixed paths, use Docker.

## Docker sandbox

`LocalSandbox` only isolates the filesystem view. Commands still run as you, with network
access. For a model you don't trust, use Docker:

```bash
docker build -t sandrail-python:3.12 docker/
sandrail run --sandbox docker --model claude-opus-5-5
```

Both the agent's commands and the grading run happen in containers with `--network none`.
