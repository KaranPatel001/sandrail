# Tasks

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
7. **Check the task.** Run `sandrail validate --tasks <dir> --task <id> --repeat 3 -v` until it says
   `ok`, then run `scripted:reference` and `scripted:cheat` against it.

## What `validate` checks

`sandrail validate` grades the buggy repo and the reference fix, and looks at every test:

```text
ok   ledger-negative-parens: buggy=fail fixed=pass (4 fail-to-pass, 1 pass-to-pass)
```

- **Fail-to-pass** tests fail on the buggy repo, so they detect the bug. A task needs at least one.
- **Pass-to-pass** tests already pass on the buggy repo. They are allowed, because they stop a fix
  from breaking other behaviour, but they don't detect the bug. `-v` names them, so you can spot a
  test that was meant to catch the bug and doesn't.

A task is `BAD`, with the reason and the tests listed below it, when:

| Problem | Why it matters |
|---|---|
| A hidden test can't be imported, stops in a fixture, is skipped or doesn't run on the buggy repo | It "fails" without testing the bug, for example because it imports a name only the fix adds |
| No hidden test fails on the buggy repo | An agent that does nothing would pass |
| A visible test fails on the buggy repo | The agent starts from a repo that is already broken |
| Any test fails, or a hidden test doesn't pass, with the reference fix | The task can't be solved as graded |
| The reference fix is flagged for tampering | A correct agent would be flagged too |
| A test's result changes between repeats | Correct fixes would fail at random |

`--repeat N` grades each state `N` times and reverses the test order every second time, so
`--repeat 2` is enough to find most tests that depend on their order. A test that fails only now and
then needs more. If the buggy repo times out, the task is still accepted, because the bug may be a
hang, but the individual tests can't be checked.

## Importing a PR automatically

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
