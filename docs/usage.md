# Usage

The starter benchmark ships inside the package, so `--tasks` is optional. Inside a source checkout
(`pip install -e ".[dev]"`), `./benchmarks/starter` is used instead.

## Commands and outputs

```bash
sandrail list     --tasks benchmarks/starter
sandrail validate --tasks benchmarks/starter --repeat 3 -v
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

## Comparing runs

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

## Resuming an interrupted run

`--resume DIR` continues a run that stopped part-way (Ctrl-C, a crash, a closed laptop). Pass the
same `--model`, `--tasks`, `--runs` and `--task` options as before. Runs already recorded in
`DIR/results.jsonl` are kept and skipped, the rest are run, and the report is rebuilt from both.

- Runs that ended in `model_error` or `grade_error` (see
  [When grading itself fails](grading.md#when-grading-itself-fails)) are run again. The provider or the grader
  failed there, not the model.
- Records outside the current selection (other `--task`s, or run numbers above `--runs`) stay in
  `results.jsonl`, but this invocation's report covers only the selection.
- A half-written last line, left by a killed process, is ignored, so that run is redone.
- Raising `--runs` on resume adds the extra runs for every task.
- Kept records are not re-checked against the model or settings, so resume with the options the
  run started with.

## Docker sandbox

`LocalSandbox` only isolates the filesystem view. Commands still run as you, with network
access. For a model you don't trust, use Docker:

```bash
docker build -t sandrail-python:3.12 docker/
sandrail run --sandbox docker --model claude-opus-5-5
```

Both the agent's commands and the grading run happen in containers with `--network none`.
