# Design: mutation testing (are the hidden tests strong enough?)

Status: **phases 1 and 2 are built** and not released yet. Phases 3 and 4 are proposals. The numbers
in §2 come from a throwaway prototype that used the real grader on the 12 starter tasks.

## 0. What phases 1 and 2 changed

The sections below are the original design. Building the first two phases changed these points:

- **The gap was bigger than the prototype showed.** With 28 wrong fixes written for all 12 tasks, 11
  passed, in 9 tasks. Most were not the kind a generator makes: `slugify-separators` accepted the
  common recipe that deletes punctuation, which turns `well-known` into `wellknown`.
- **Nine tasks got new hidden tests, not five:** 16 tests in total. All 28 wrong fixes are now
  rejected, and all 12 correct ones are accepted.
- **The 13 undecided survivors (§2) are settled.** Eleven changed documented or clearly intended
  behaviour and are now rejected. Two are left alone, because the task never says what should happen:
  `-(5)` as an amount, and a space inside a version number.
- **Six of the prototype's 178 versions still pass:** those two, and the four that behave the same as
  the reference.
- **A wrong fix must be rejected by a failing test.** One that doesn't even import is reported as a
  problem, because a typo in it would otherwise look like a strong test.

## 1. Problem

A pass means "the hidden tests passed", so it is only as good as those tests. If they are weak, a
wrong fix is scored as solved, and an RL agent is rewarded for it. Nothing in Sandrail detects this
today:

- `sandrail validate` shows that the tests reject the *original* bug and accept the reference fix.
  It says nothing about other wrong fixes.
- `sandrail audit` shows that a score is reproducible. A weak test gives the same wrong answer every
  time.

The idea is to grade fixes we know are wrong and see whether the hidden tests reject them. Each one
that passes points at something the tests don't check.

## 2. What a prototype found

The prototype made small changes to each reference fix (flip a comparison, change a number, drop a
statement, put one part of the bug back) and graded each result. It changed only functions the fix
touches.

| | Wrong versions | Rejected | Passed |
|---|---|---|---|
| On the lines the fix changed | 56 | 49 | 7 |
| Elsewhere in the same functions | 122 | 102 | 20 |
| **Total** | **178** | **151** | **27** |

Each of the 27 was then compared with the reference on hand-picked inputs:

| What the 27 were | Count | What to do |
|---|---|---|
| They break something the task's instruction asks for | 10 | Add a hidden test |
| They change other existing behaviour, such as input validation | 13 | Decide case by case |
| They behave the same as the reference | 4 | Nothing |

Another 12 fixes were written by hand: 8 wrong ones, and 4 that are correct but differ from the
reference. All 4 correct ones passed. **Three of the 8 wrong ones passed too:**

| Task | Wrong fix that passes | Missing test |
|---|---|---|
| `semver-numeric-compare` | Pads each part to two digits and still compares strings, so `1.100.0` sorts before `1.20.0` | A part with three digits |
| `merge-touching-intervals` | Only ever merges into the first interval, so `[(1, 2), (5, 6), (6, 8)]` stays unmerged | A merge after a gap |
| `paginate-last-page` | `has_prev` is always true | A check that `has_prev` is false on page 1 |

Four things follow for the design:

1. **Generated changes are not enough.** `semver-numeric-compare` rejected the only wrong version on
   its changed line, a perfect score, and still accepts a wrong fix an agent could easily write.
   Hand-written wrong fixes are needed too.
2. **A score with a cutoff points at the wrong task.** The [audit design](run-audit.md) suggested
   labelling tasks below 70% as weak. Only `retry-swallows-error` falls below that (67%), and none
   of its survivors breaks the instruction. `merge-touching-intervals` scores 85% and has a real
   gap. Six of the 12 tasks have just one wrong version on their changed lines, so a percentage of
   those says nothing.
3. **Look at the whole function, not only the changed lines.** Seven of the 10 real gaps were
   outside the changed lines.
4. **It is affordable.** All 190 grades, including 12 controls, took 65 seconds with 8 workers on a
   12-core machine. Four wrong versions hung and had to be timed out.

## 3. Goals and non-goals

**Goals**

1. Show a task author which wrong fixes their hidden tests accept, as short readable diffs.
2. Let the author record wrong fixes that must be rejected and correct fixes that must pass, and
   check them on every `validate`.
3. Keep a reviewed record of the survivors that are fine, so a new gap stands out.
4. Stay offline and free: no API calls.

**Non-goals**

- A quality score with a pass mark (§2, point 2).
- Changing any agent's score. This checks tasks, not runs.
- Proving that tests are complete. No survivors means "none of the wrong fixes we tried", not "none
  exist".
- Using an existing mutation testing tool. Those run a project's own tests in its own checkout. Here
  each wrong version has to go through Sandrail's grader, with hidden tests from outside the repo,
  or the result wouldn't match how agents are scored.

## 4. Hand-written fixes

Two optional folders sit next to `solution/` and use the same layout, one subfolder per fix:

```
benchmarks/starter/semver-numeric-compare/
  repo/  hidden_tests/  solution/  task.yaml
  wrong_fixes/two-digit-padding/versions/semver.py
  correct_fixes/map-int/versions/semver.py
```

`sandrail validate` grades them along with the reference fix. A task is rejected when a wrong fix
passes, or when a correct one fails:

```text
BAD  semver-numeric-compare: buggy=fail fixed=pass (5 fail-to-pass, 0 pass-to-pass)
       - the hidden tests accept a wrong fix: two-digit-padding
```

`correct_fixes/` guards the other direction. Tests written to reject more wrong fixes can become so
specific that they reject a correct one, which is how a false negative starts.

Each fix adds one grade, between one and two seconds on the starter tasks. Two or three per task is
enough: the partial fix, the shortcut, and the fix that only handles the example in the instruction.

## 5. Generated wrong fixes

A new command, because it is slower than `validate` and needs a person to read the result:

```bash
sandrail mutate --task merge-touching-intervals      # every function the fix touches
sandrail mutate --tasks benchmarks/starter --jobs 8
sandrail mutate --task big-task --max 100 --seed 0   # a repeatable sample for large fixes
```

```text
merge-touching-intervals: 26 wrong versions, 22 rejected, 4 to review
  spans/intervals.py:9    merged[-1][1]  ->  merged[0][1]
  spans/intervals.py:10   merged[-1] =   ->  merged[0] =
  ...
```

It exits with 1 while there are survivors to review, and `--out FILE` writes the details as JSON,
including which tests rejected each version.

### Kinds of change

| Change | Example | Passed in the prototype |
|---|---|---|
| Put one part of the bug back | revert a single hunk of the fix | 1 of 4 |
| Comparison | `<` to `<=`, `==` to `!=`, `in` to `not in` | 3 of 12 |
| Number | `n` to `n + 1` and `n - 1` | 13 of 50 |
| Drop one side of `and` / `or` | `a and b` to `a` | 3 of 8 |
| Condition never true | `if x:` to `if False:` | 3 of 15 |
| Drop a statement | an assignment, call, `raise` or `return` | 4 of 58 |
| Arithmetic, `and`/`or` swap, `min`/`max` swap, drop `not` or `-`, flip a boolean | `+` to `-` | 0 of 31 |

The last row found nothing on the starter tasks. The proposal keeps those changes, because they are
cheap and 12 small tasks are too few to rule them out.

Strings are never changed. A changed path or shell command could do real damage when it runs (§8),
and most changed strings are noise. The cost is that a bug in a regular expression gets almost no
generated versions, so tasks like `slugify-separators` depend on hand-written wrong fixes.

Only Python files are changed. Versions that don't compile, or that repeat the reference or the
original bug, are skipped.

### Results

| Result | Meaning |
|---|---|
| `rejected` | The grade failed. A timeout counts, and is recorded as one. |
| `survived` | The grade passed, and nobody has reviewed it yet. |
| `accepted` | The grade passed, and the author recorded why that is fine (§6). |
| `infra` | The sandbox failed. It is retried once, then reported and never counted as rejected. |

The unchanged reference is graded first, in the same way. If it fails, the command stops, because
every result after that would be meaningless. Its running time also sets the limit for the others
(five times as long, at least 10 seconds), so a hanging version doesn't use up the task's full
two-minute timeout.

## 6. Reviewing survivors

For each survivor there is one question: **does the instruction, or the documentation in the repo,
say what should happen here?**

- **Yes:** the hidden tests have a gap. Add a test, and keep the wrong fix if it is a plausible one.
- **No:** don't add a test. It would fail agents for something nobody told them, which turns a
  false pass into a false negative. Record it instead.

Reviewed survivors go into `mutants.yaml` in the task folder:

```yaml
accepted:
  - file: retrying/retry.py
    from: "range(1, times + 1)"
    to: "range(1, times + 2)"
    reason: equivalent    # the last attempt always returns or raises
  - file: ledger/amounts.py
    from: 's.startswith("-")'
    to: "False"
    reason: unspecified   # changes inputs like "-(5)", which the task doesn't mention
```

Entries match on the code, not on line numbers, so they survive unrelated edits. If the same code
appears twice in a file, an `occurrence` number tells the two apart. An entry that no longer matches
anything is reported as stale, so the list can't quietly hide a new gap.

## 7. Fixing the starter tasks

The prototype's findings call for new hidden tests in five tasks:

| Task | Add |
|---|---|
| `semver-numeric-compare` | A three-digit part, such as `1.100.0` against `1.20.0` |
| `merge-touching-intervals` | A nested and a touching interval after a gap: `[(1, 2), (5, 9), (6, 7), (9, 10)]` |
| `paginate-last-page` | `has_prev` on the first and second page (only the last page was checked) |
| `ledger-negative-parens` | An amount that doesn't end in 0, such as `(12.34)`, and a lone closing parenthesis, such as `12)` |
| `query-string-equals` | `+` in a key, which the instruction says must keep working |

Run against the prototype's results, these tests accept the reference fix and reject all 10 survivors
that break an instruction, and all three wrong fixes written by hand.

The 13 survivors that change other behaviour get the question from §6 at the same time. A few are
described in a docstring and may need a test too. Settling them now means the benchmark changes only
once.

**This changes the benchmark.** Pass rates from before and after can't be compared for these tasks,
and patches saved before the change become `unauditable`, because the hidden tests are part of the
task's digest. So every change should land in one release, with a changelog entry that says so.
`wrong_fixes/`, `correct_fixes/` and `mutants.yaml` are not part of the digest and can change at any
time.

## 8. Risks

- **Running changed code.** A wrong version can do things the reference never does, such as delete
  files because a condition was flipped. `sandrail mutate` takes `--sandbox docker` like `run` does,
  and the docs would recommend it for any task that writes files or runs commands. Under
  `LocalSandbox` the code runs as your user.
- **Leaking the answers.** The new files describe the bug and its fix, so they must be as secret as
  `solution/`. They are never copied into a workspace, and the check that flags commands reaching
  for the answer key has to learn the new names.
- **Review fatigue.** Seventeen of the prototype's 27 survivors broke nothing the
  instruction asks for. If larger tasks
  produce hundreds, people will accept them without reading. Survivors on changed lines are listed
  first, and `--max` limits the rest.
- **Overfitting the tests.** Adding a test for every survivor would make the hidden tests describe
  the reference instead of the behaviour. The question in §6 and `correct_fixes/` are the defence.

## 9. Changes by module

| Module | Change |
|---|---|
| `mutate.py` (new) | Finds the functions a fix touches, makes the wrong versions, grades them in parallel, matches `mutants.yaml` |
| `validate.py` | Grades `wrong_fixes/` and `correct_fixes/` |
| `task.py` | Reads the two folders and `mutants.yaml` |
| `grader.py` | Adds the new names to the answer-key check. `grade_changes()` already does the grading and returns the result of every test |
| `cli.py` | `sandrail mutate` |
| `benchmarks/starter/` | Hand-written fixes for all 12 tasks, new tests for five |

No new dependency: Python's `ast` module is enough.

**How it is tested.** A small fixture task with a deliberately weak test must report one known
survivor, and none once the test is strengthened. A wrong fix that passes and a correct fix that
fails must each make `validate` reject the task. CI then runs `mutate` on the starter set and fails
on any survivor that hasn't been reviewed.

## 10. Plan

| Phase | Scope | Size |
|---|---|---|
| **1** (done) | `wrong_fixes/` and `correct_fixes/` in `validate`, with fixes for the 12 starter tasks | Small |
| **2** (done) | New hidden tests for the five weak starter tasks, and a decision on the other 13 survivors | Small |
| **3** | `sandrail mutate`, `mutants.yaml`, and the CI check | Medium |
| **4** (later) | Reuse failed agent patches from `results/` as wrong fixes: free, and more realistic than anything generated. Mark passes on tasks with unreviewed survivors in `audit.md` | Medium |

Phases 1 and 2 belong together. Phase 1 makes `validate` reject three starter tasks, and phase 2
fixes them. They are also the most useful part on their own, because all three wrong fixes in §2
were hand-written.

## 11. Open questions

1. **Should `validate` require at least one wrong fix per task?** Proposed: no. Print a note when a
   task has none, so existing custom tasks keep working.
2. **Should CI run `mutate` on every push?** Proposed: only when `benchmarks/`, `mutate.py` or
   `grader.py` changes, because the result can't change otherwise.
3. **Should the changed starter tasks keep their names?** Proposed: yes, with the changelog entry
   from §7. A `starter-v2` folder would keep old results comparable, but we don't know of any
   published ones.
