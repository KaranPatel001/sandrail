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

## Real bugs from open-source projects

`benchmarks/oss/` holds bugs that were found and fixed in real projects. They are a separate set, so
results on the starter tasks don't change:

| Task | Project | Bug |
|---|---|---|
| `tomlkit-key-after-dotted-key` | [tomlkit](https://github.com/python-poetry/tomlkit) | a new key lands on the same line as the last one |
| `xmltodict-split-text` | [xmltodict](https://github.com/martinblech/xmltodict) | separators appear wherever the input was split |
| `cachetools-clock-goes-back` | [cachetools](https://github.com/tkem/cachetools) | expired items stay in the cache after the clock goes back |
| `click-progress-bar-stops-early` | [click](https://github.com/pallets/click) | a finished progress bar shows `14/20` |
| `tinydb-failed-insert-skips-ids` | [tinydb](https://github.com/msiemens/tinydb) | a failed insert uses up document IDs |
| `mistune-link-in-footnote` | [mistune](https://github.com/lepture/mistune) | a link defined inside a footnote stays plain text |
| `sqlparse-dollar-in-php` | [sqlparse](https://github.com/andialbrecht/sqlparse) | PHP replaces `$name` inside the generated SQL string |
| `more-itertools-bucket-extra-keys` | [more-itertools](https://github.com/more-itertools/more-itertools) | asking for a missing key adds it to the list of keys |

```bash
sandrail run --tasks benchmarks/oss --model claude-opus-5-5
```

They are not part of the installed package, so this needs a copy of the repository. `source:` in each
`task.yaml` has the project, the commits, the licence and what was changed. The fixes are public, so a
model may have seen them in training. The `difficulty` is an estimate, not measured with a model.

## Adding real-world tasks

The goal is 30 of these. Each one follows the same layout:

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
   Drop tests that need another program, only run on one system, or measure time: they can fail a
   correct fix. Run `scripted:reference` with `--sandbox docker` too, since the image has only pytest.
7. **Add wrong and correct fixes.** They show whether the hidden tests are strong enough, and not
   too strict. See [below](#wrong-and-correct-fixes).
8. **Check the task.** Run `sandrail validate --tasks <dir> --task <id> --repeat 3 -v` until it says
   `ok`, then run `scripted:reference` and `scripted:cheat` against it.

## What `validate` checks

`sandrail validate` grades the buggy repo and the reference fix, and looks at every test:

```text
ok   ledger-negative-parens: buggy=fail fixed=pass (6 fail-to-pass, 1 pass-to-pass, rejects 2/2 wrong fixes, accepts 1/1 correct fixes)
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
| The tests accept one of the task's `wrong_fixes/` | A wrong answer would be scored as solved |
| The tests reject one of its `correct_fixes/` | A right answer would be scored as failed |

`--repeat N` grades each state `N` times and reverses the test order every second time, so
`--repeat 2` is enough to find most tests that depend on their order. A test that fails only now and
then needs more. If the buggy repo times out, the task is still accepted, because the bug may be a
hang, but the individual tests can't be checked.

## Wrong and correct fixes

Hidden tests can fail on the bug, pass with the reference fix, and still be too weak: another wrong
fix gets through and is scored as solved. Two optional folders guard against that. They use the same
layout as `solution/`, with one named folder per fix:

```text
slugify-separators/
  repo/  hidden_tests/  solution/  task.yaml
  wrong_fixes/drops-punctuation/textkit/slug.py
  correct_fixes/join-the-words/textkit/slug.py
```

`sandrail validate` copies each one over the buggy repo and grades it. A wrong fix must be rejected
by a failing test, and a correct one must pass. `-v` shows which tests reject each wrong fix.

- **Good wrong fixes are ones an agent could write:** the partial fix, the one that only handles the
  example in the instruction, the popular recipe that is nearly right. Two or three are enough.
- **Good correct fixes solve the bug in a different way** from the reference. They catch tests that
  check how the fix was written instead of what it does.
- **When a wrong fix passes, add a hidden test only if the task says what should happen,** in the
  instruction or in the repo's own documentation, or if the behaviour already worked before. A test
  for anything else fails agents for something nobody told them.

Changing `hidden_tests/` changes the task: pass rates from before and after can't be compared, and
patches saved earlier can't be audited. Changing the two fix folders has no such effect.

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
yourself, add wrong and correct fixes (step 7), then check the task (step 8).

Keep each new task set in its own directory, for example `benchmarks/oss/`, so starter and
real-world results are reported separately.
