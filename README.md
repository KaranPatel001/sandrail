# Sandrail

[![PyPI](https://img.shields.io/pypi/v/sandrail)](https://pypi.org/project/sandrail/)
[![Python](https://img.shields.io/pypi/pyversions/sandrail)](https://pypi.org/project/sandrail/)
[![CI](https://github.com/KaranPatel001/sandrail/actions/workflows/ci.yml/badge.svg)](https://github.com/KaranPatel001/sandrail/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](https://github.com/KaranPatel001/sandrail/blob/main/LICENSE)

**Did the coding agent fix the bug, or just make the tests pass?**

Sandrail runs a coding agent on bug-fix tasks in a sandbox, then grades the result with hidden
tests the agent never saw. It throws away and flags any attempt to tamper with the tests.

![Sandrail flags an agent that cheats, then grades and audits a real fix](https://raw.githubusercontent.com/KaranPatel001/sandrail/main/docs/assets/demo.gif)

## Quick start

No API key needed: this runs scripted agents on the 12 bundled tasks.

```bash
pip install "sandrail[claude]"
sandrail run --model scripted:reference   # a correct agent: 12/12
sandrail run --model scripted:cheat       # a cheating agent: 0/12, every run flagged
```

To test a real model, set `ANTHROPIC_API_KEY`. These calls are billed.

```bash
sandrail run --model claude-opus-5-5 --runs 3
```

Each run writes a `report.md` with the pass rate, steps, tokens, estimated cost and any flags.

> `LocalSandbox`, the default, is not a security boundary. For a model you don't trust, use
> [`--sandbox docker`](https://github.com/KaranPatel001/sandrail/blob/main/docs/usage.md#docker-sandbox).

## Why the grader is strict

An agent can turn a test run green without fixing anything. An audit of Sandrail's own code
confirmed four ways to do it, and we found a fifth later. Each now has a regression test:

| Trick | What stops it |
|---|---|
| Add a `pytest.py` that prints "4 passed" | Grading starts the real pytest and flags the file |
| Add a pytest config that loads a plugin turning failures into passes | Only the original repo's config is used |
| Hide a config change behind comments or odd syntax | Config files are parsed before they are compared |
| Force exit code 0 and fake the summary line | Every expected hidden test must pass in a separate report |
| Switch the tests off from inside the source code | A pass must also fail copies of the tests that expect a wrong answer |

[How grading works](https://github.com/KaranPatel001/sandrail/blob/main/docs/grading.md), including what it still can't catch.

## Features

| Command | What it does |
|---|---|
| `sandrail compare A B` | Compares runs, with confidence intervals, pass@k and per-task differences |
| `sandrail audit DIR` | Grades saved patches again to find scores that don't hold up |
| `sandrail signal DIR` | Shows which tasks are too hard, useful or too easy to train a model on |
| `sandrail import-pr owner/repo#123` | Turns a merged bug-fix PR into a draft task |
| `sandrail attack` | Tries known cheats on the grader and shows whether each one is caught |
| `sandrail list` | Lists the tasks, or prints them as JSON with `--json` |
| `sandrail validate` | Checks that hidden tests fail before the fix, pass after it and aren't flaky |

There is also a Gym-style [RL environment](https://github.com/KaranPatel001/sandrail/blob/main/docs/rl-environment.md) over the same tools and
grader. Its reward drops when the agent tampers with grading:

```python
from sandrail.env import SandrailEnv
from sandrail.task import default_tasks_dir

env = SandrailEnv.from_path(default_tasks_dir(), seed=0)
obs, info = env.reset()
obs, reward, terminated, truncated, info = env.step({"tool": "list_files"})
env.close()
```

## Documentation

- [Usage](https://github.com/KaranPatel001/sandrail/blob/main/docs/usage.md): commands, outputs, comparing and resuming runs, Docker
- [Grading and auditing](https://github.com/KaranPatel001/sandrail/blob/main/docs/grading.md): hidden tests, reward-hacking checks, limitations
- [Tasks](https://github.com/KaranPatel001/sandrail/blob/main/docs/tasks.md): the starter set, and adding your own
- [RL environment](https://github.com/KaranPatel001/sandrail/blob/main/docs/rl-environment.md)
- [Architecture](https://github.com/KaranPatel001/sandrail/blob/main/docs/architecture.md): modules, the agent loop and the Claude adapter
- [Changelog](https://github.com/KaranPatel001/sandrail/blob/main/CHANGELOG.md)

## Status

Sandrail is alpha software. The 12 starter tasks are small and only check that the harness works;
they are too easy to rank strong models. Next is a set of 30 real open-source bug fixes.

## Contributing

Found a way to fool the grader? That is the most useful thing you can report. See
[CONTRIBUTING.md](https://github.com/KaranPatel001/sandrail/blob/main/CONTRIBUTING.md) for this, new tasks and code changes.

To report a sandbox escape or a leaked secret, follow
[SECURITY.md](https://github.com/KaranPatel001/sandrail/blob/main/SECURITY.md) instead of opening an issue.

## Citing

If you use Sandrail in research, use **Cite this repository** on GitHub or
[CITATION.cff](https://github.com/KaranPatel001/sandrail/blob/main/CITATION.cff).

## License

[MIT](https://github.com/KaranPatel001/sandrail/blob/main/LICENSE)
