# Architecture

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

## Harness

| Module | What it does |
|---|---|
| `sandrail/sandbox.py` | `Sandbox` interface. `LocalSandbox` copies the task repo to a temp dir and runs commands with `subprocess` under a timeout, killing the whole process tree when time runs out. Only an allowlist of environment variables (`PATH`, `HOME`, locale, temp dirs and similar) reaches commands, so API keys, tokens and agent sockets stay on the host. `DockerSandbox` uses the same copy but runs every command in a named throwaway container with `--network none`, no capabilities, `no-new-privileges`, memory/CPU/pid limits, the host user's uid on POSIX, and the workspace mounted at `/workspace`. A command that times out has its container killed. |
| `sandrail/tools.py` | The five agent tools (`list_files`, `read_file`, `edit_file`, `write_file`, `run_command`). Each one has a JSON schema for tool calling. Every path is resolved inside the workspace, so absolute paths, drive letters, `..` and symlinks that point outside are rejected. Bad input comes back to the model as an error result and never raises. |
| `sandrail/agent.py` | The loop: the model picks tools, the sandbox runs them, and the output is trimmed (head and tail kept) before it goes back into context. It repeats until the model stops calling tools or a limit is hit: `max_steps`, the token budget, a refusal, or a model error. A turn cut off by the output token limit (`max_tokens`) has its tool calls skipped, because their inputs may be incomplete, and the model is told to continue in smaller steps. Each model turn and tool call is written to a JSONL trajectory. |
| `sandrail/models/` | `Model` interface, `ScriptedModel` (deterministic, for tests and baselines), and `ClaudeModel` (official `anthropic` SDK). |
| `sandrail/retry.py` | Retries transient model errors (rate limits, timeouts, 5xx) with backoff that honours `Retry-After`. |
| `sandrail/grader.py` | Hidden-test grading, reward-hacking detection, and the scan of trajectories for answer-key access ([Grading](grading.md)). |
| `sandrail/validate.py` | Checks the outcome of every test before and after the reference fix, and across repeats. Used by `sandrail validate` and `import-pr --validate`. |
| `sandrail/runner.py`, `report.py`, `cli.py` | Run tasks × N, write `results.jsonl`, `trajectories/`, and `report.md`; `--resume` continues an interrupted run. |
| `sandrail/patches.py`, `audit.py` | Save each run's patch; `sandrail audit` re-grades it and gives a verdict on the score. |
| `sandrail/processes.py` | Starts the commands of `LocalSandbox` so that everything they start can be stopped later: process groups on Linux and macOS, a job object on Windows. Programs left running are stopped before grading and when the sandbox closes. |
| `sandrail/parallel.py` | `--jobs`: runs tasks in threads, makes host commands take turns, limits how many run at once, and stops everything on Ctrl-C ([Running several tasks at once](usage.md#running-several-tasks-at-once)). |
| `sandrail/stats.py`, `compare.py` | Wilson intervals, unbiased pass@k, paired bootstrap; the `sandrail compare` report. |
| `sandrail/learning.py` | `sandrail signal`: how likely a group of attempts at each task is to hold both a pass and a fail. |
| `sandrail/env.py` | `SandrailEnv`, the Gym-style RL environment, and `run_episode`. |
| `sandrail/importer.py` | `sandrail import-pr`: a merged GitHub PR becomes a draft task. |

The conversation is **append-only**. Each tool result is trimmed once, when it is created, and is
never edited afterwards. That keeps prompt caches valid. It also matters for providers that check
replayed reasoning blocks against the original history.

## Claude adapter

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

## Transient model errors

A rate limit or a dropped connection says nothing about the model, so the agent loop retries the
same request before giving up: up to 5 attempts per model call, waiting between 0.5 s and 30 s with
exponential backoff and jitter, and honouring a `Retry-After` header. Retried errors are HTTP 408,
409, 429, 500, 502, 503, 504 and 529, plus timeouts and connection failures. Everything else
(a bad request, an invalid key, an exhausted quota) ends the run as `model_error` at once. Such a run
has [no score](usage.md#runs-without-a-score).

The one exception is a conversation that no longer fits the model's context window. The API reports it
as a bad request too, but it is a limit of the model, so the run ends as `context_limit` and is scored.

Retries don't use up steps. Each one is written to the trajectory as a `retry` event, and the
count is stored as `retries` in `results.jsonl`. The Claude adapter turns off the SDK's own retries
so the two layers don't multiply.

The token budget counts input plus output tokens summed across every model call, and the full
context is re-sent each call. So budget use grows roughly with the square of the number of steps.
