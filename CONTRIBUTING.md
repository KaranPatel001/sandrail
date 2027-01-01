# Contributing to Sandrail

Bug reports, new tasks and pull requests are welcome. To find a place to start, look at the issues
labelled [good first issue](https://github.com/KaranPatel001/sandrail/labels/good%20first%20issue)
or [help wanted](https://github.com/KaranPatel001/sandrail/labels/help%20wanted), and comment on one
so it can be assigned to you.

## Fooled the grader?

If a run can pass without fixing the bug, please
[report it](https://github.com/KaranPatel001/sandrail/issues/new?template=grading-bypass.yml). Include the files that do it.
A failing test in the style of `tests/test_hardening.py` is ideal. Known limits are listed in
[docs/grading.md](docs/grading.md#limitations).

A sandbox escape or a leaked secret is different: report it privately as described in
[SECURITY.md](SECURITY.md).

## Set up

You need Python 3.12 or newer and git.

```bash
python -m venv .venv && .venv/bin/pip install -e ".[dev]"   # Windows: .venv\Scripts\pip
python -m pytest -q
```

The tests cover every module using `ScriptedModel`, a fake Anthropic client, and real local git
repos (for `import-pr`, with the GitHub API stubbed). They make no network calls and need no API
key. `tests/test_hardening.py` replays the grading exploits found in the code audit, such as a
workspace `pytest.py`, plugin injection through `pytest.toml`, a faked exit code, and skipped
hidden tests. Each one must fail to pass. CI runs on Linux and Windows, with
Python 3.12 and 3.13: the test suite, `sandrail validate`, and both scripted baselines.

The full suite takes a few minutes, because many tests start their own pytest. While working, run
only the file you need, for example `python -m pytest -q tests/test_grader.py`.

## Pull requests

- For anything large, open an issue first so we can agree on the approach.
- Add a test that fails without your change.
- Changes to `grader.py` need a test showing that a real fix still passes, as well as one showing
  the cheat no longer does.
- Tests must not call the network or need an API key. Use `ScriptedModel`.
- Update the docs when a command or an output changes.
- Add a line under "Unreleased" in [CHANGELOG.md](CHANGELOG.md) for anything users will notice.

## Adding a task

[docs/tasks.md](docs/tasks.md) describes the layout and how to import a merged PR. Before opening a
pull request, check that:

- `sandrail validate` prints `ok` for the task;
- `wrong_fixes/` has at least two wrong fixes an agent could plausibly write, and `correct_fixes/` has
  one that differs from the reference;
- the instruction describes the symptom and doesn't give away the fix;
- the tests run offline in a few seconds;
- code taken from another project keeps its license file and names its source in `task.yaml`.
