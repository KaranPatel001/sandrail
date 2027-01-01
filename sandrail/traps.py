"""Trap tests: copies of the hidden tests that honest code cannot pass.

Code under test shares a process with pytest, so it can switch the tests off, or return an object
that claims to be equal to everything. To notice that, the grader runs the hidden tests again with
some checks changed so that they contradict the original. A correct fix passes the original and
fails the copy. Code that passes both did not earn the pass.

A cheat may look for the traps and behave only there, so a trap must not look like one:

* an expected answer changes by one character, in place: ``== 42`` becomes ``== 47`` and
  ``== "a-b"`` becomes ``== "a-d"``, also in a ``parametrize`` table or a local variable;
* only a check without such an answer is turned around: ``x in y`` becomes ``x not in y``, and
  ``raises(ValueError)`` names another common exception;
* the copies keep the path, names and layout of the originals.

To tell such a trap from the real test, a patch has to know the right answer.

Blaming honest code would be worse than missing a cheat. So a check is only changed where no code
can meet both versions: never an input, a tolerance or a rounding argument, and next to ``approx``
only by far more than it tolerates. Anything unclear gets no trap.

This module only writes the changed files. ``grader.py`` runs them and decides, and it uses a trap
only after seeing the reference solution fail it.
"""

from __future__ import annotations

import ast
import builtins
import random
import re
import string
import warnings
from collections import Counter
from dataclasses import dataclass, field
from typing import Iterator

# Checks changed per test, one per round. Every round costs one more pytest run.
MAX_ROUNDS = 3

# (test file, enclosing class names, function name)
TestKey = tuple[str, tuple[str, ...], str]


@dataclass
class TrapSet:
    files: dict[str, bytes] = field(default_factory=dict)
    # Every test with a changed check, and how many rows its `parametrize` table has. 0 if it has
    # none, or if several tables are combined, so that its rows can't be told apart.
    tests: dict[TestKey, int] = field(default_factory=dict)


@dataclass
class _Edit:
    """Source text to replace, as byte offsets into the file."""
    begin: int
    end: int
    new: str


@dataclass
class _Leaf:
    """A constant that is part of an expected answer."""
    node: ast.expr
    tolerance: tuple[float, float] | None = None  # relative and absolute, when nearby numbers pass too


@dataclass
class _Check:
    # The expected answers, by row of the `parametrize` table. Key None: written in the test itself.
    answers: dict[int | None, list[_Leaf]]
    turned: ast.AST | None = None  # what to turn around when there is no answer to change
    rows: int = 0
    raises: bool = False  # `turned` is the exception a `raises` expects


def make_traps(
    hidden: dict[str, bytes], round_: int, seed: int, focus: dict[TestKey, set[int] | None] | None = None
) -> TrapSet:
    """The hidden test files with the ``round_``-th check of every test contradicted.

    In a ``parametrize`` table that means every row. With ``focus``, only those tests are changed,
    and in a table only those rows (None for all). The same seed changes a test or row in the same
    way, whatever else is in focus.
    """
    traps = TrapSet()
    for path, data in hidden.items():
        if not path.endswith(".py") or path.rsplit("/", 1)[-1] == "conftest.py":
            continue
        try:
            source = _Source(data)
            edits: list[_Edit] = []
            changed: dict[TestKey, int] = {}
            for names, checks in source.tests():
                key = (path, names[:-1], names[-1])
                if round_ >= len(checks) or (focus is not None and key not in focus):
                    continue
                check = checks[round_]
                found = source.contradict(check, focus[key] if focus is not None else None, f"{seed}/{round_}/{key}")
                if found:
                    edits += found
                    changed[key] = check.rows
            if not edits:
                continue
            for edit in sorted(edits, key=lambda e: e.begin, reverse=True):
                data = data[:edit.begin] + edit.new.encode("utf-8") + data[edit.end:]
            with warnings.catch_warnings():
                warnings.simplefilter("error")  # a new warning would give the trap away
                compile(data, path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError, RecursionError, Warning):
            continue  # no trap is better than a broken one
        traps.files[path] = data
        traps.tests |= changed
    return traps


# Checks that fail whatever the project does, by the name of the tool they use. One is only of
# interest where the tests use that tool too.
IMPOSSIBLE = {
    "assert": "assert {} == {}",
    "raises": "__import__('pytest').raises(KeyError, int, 'x{}{}')",
    "approx": "assert {} == __import__('pytest').approx({})",
    "assertEqual": "__import__('unittest').TestCase().assertEqual({}, {})",
    "assertRaises": "__import__('unittest').TestCase().assertRaises(KeyError, int, 'x{}{}')",
}


def make_impossible(hidden: dict[str, bytes], keys: set[TestKey], tool: str, seed: int) -> TrapSet:
    """The hidden test files with some tests replaced by one line of ``IMPOSSIBLE``.

    Nothing of the project runs in such a test, so an honest mistake can't make it pass, such as an
    ``__eq__`` that is always true or a ``with`` block that hides errors. Only code that changed how
    tests run or how they are reported can.
    """
    traps = TrapSet()
    for path in sorted({key[0] for key in keys}):
        data = hidden[path]
        if tool.encode() not in data:
            continue
        try:
            source = _Source(data)
            edits: list[_Edit] = []
            changed: dict[TestKey, int] = {}
            for names, test in source.functions():
                key = (path, names[:-1], names[-1])
                if key not in keys:
                    continue
                left, right = random.Random(f"{seed}/{key}").sample(range(2, 100), 2)
                edits.append(_Edit(source.span(test.body[0])[0], source.span(test.body[-1])[1], IMPOSSIBLE[tool].format(left, right)))
                # The project's own decorators could hide the failure. Without one that fills in
                # arguments the test ends in an error, and then it proves nothing.
                edits += [_Edit(*source.span(d), "(lambda f: f)") for d in test.decorator_list
                          if not source.text(d).startswith(("pytest.", "unittest."))]
                changed[key] = 0
            for edit in sorted(edits, key=lambda e: e.begin, reverse=True):
                data = data[:edit.begin] + edit.new.encode("utf-8") + data[edit.end:]
            compile(data, path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError, RecursionError):
            continue
        if changed:
            traps.files[path] = data
            traps.tests |= changed
    return traps


# Calls that only wrap their arguments, so another argument means another value. Anything else may
# round, sort or look up, and could give the same value for two arguments.
_WRAPPERS = {
    "decimal": {"Decimal"}, "fractions": {"Fraction"}, "uuid": {"UUID"},
    "datetime": {"date", "datetime", "time", "timedelta"},
    "pathlib": {"Path", "PurePath", "PurePosixPath", "PureWindowsPath"},
    "collections": {"OrderedDict", "Counter", "deque"},
}
_BUILTIN_WRAPPERS = {"list", "tuple", "set", "frozenset", "dict"}
_EQUAL_METHODS = {
    "assertEqual", "assertListEqual", "assertTupleEqual", "assertSetEqual", "assertDictEqual",
    "assertSequenceEqual", "assertMultiLineEqual", "assertCountEqual",
}
_OPPOSITE_METHODS = {
    "assertEqual": "assertNotEqual", "assertTrue": "assertFalse", "assertIn": "assertNotIn",
    "assertIs": "assertIsNot", "assertIsNone": "assertIsNotNone", "assertIsInstance": "assertNotIsInstance",
    "assertLess": "assertGreaterEqual", "assertGreater": "assertLessEqual",
}
_OPPOSITE_METHODS |= {new: old for old, new in _OPPOSITE_METHODS.items()}
_OPPOSITE_OPERATORS = {
    ast.Eq: "!=", ast.NotEq: "==", ast.In: "not in", ast.NotIn: "in", ast.Is: "is not", ast.IsNot: "is",
    ast.Lt: ">=", ast.GtE: "<", ast.Gt: "<=", ast.LtE: ">",
}
_EXCEPTIONS = (KeyError, RuntimeError, IndexError, AttributeError, TypeError, ValueError, ZeroDivisionError, OSError)
# For a test that accepts nearly any exception: ones that ordinary code never raises.
_RARE_EXCEPTIONS = (BufferError, FloatingPointError, StopAsyncIteration, ProcessLookupError)
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


class _Source:
    def __init__(self, data: bytes):
        self.data = data
        self.tree = ast.parse(data.decode("utf-8"))
        if b"\r" in data.replace(b"\r\n", b""):
            raise ValueError("a line break that the offsets below would miss")
        self.starts = [0]  # ast columns are UTF-8 byte offsets
        for line in data.split(b"\n"):
            self.starts.append(self.starts[-1] + len(line) + 1)
        self.wrappers = set(_BUILTIN_WRAPPERS)
        self.loads = Counter(n.id for n in ast.walk(self.tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))
        for node in ast.walk(self.tree):  # a name that is defined again, as in `from pkg import set`, no longer counts
            if isinstance(node, (ast.FunctionDef, ast.ClassDef)):
                self.wrappers.discard(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                self.wrappers -= {a.asname or a.name for a in node.names}
        for node in self.tree.body:
            if isinstance(node, ast.ImportFrom) and not node.level:
                self.wrappers |= {a.asname or a.name for a in node.names if a.name in _WRAPPERS.get(node.module or "", ())}
            elif isinstance(node, ast.Import):
                for a in node.names:
                    self.wrappers |= {f"{a.asname or a.name}.{name}" for name in _WRAPPERS.get(a.name, ())}

    def span(self, node: ast.AST) -> tuple[int, int]:
        return self.starts[node.lineno - 1] + node.col_offset, self.starts[node.end_lineno - 1] + node.end_col_offset

    def text(self, node: ast.AST) -> str:
        begin, end = self.span(node)
        return self.data[begin:end].decode("utf-8")

    # --- finding the checks ---------------------------------------------------------------

    def functions(self) -> Iterator[tuple[tuple[str, ...], ast.FunctionDef | ast.AsyncFunctionDef]]:
        """Every test, with the names of its classes and its own."""
        def visit(body: list[ast.stmt], prefix: tuple[str, ...]) -> Iterator:
            for node in body:
                if isinstance(node, ast.ClassDef):
                    yield from visit(node.body, (*prefix, node.name))
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                    yield (*prefix, node.name), node

        return visit(self.tree.body, ())

    def tests(self) -> list[tuple[tuple[str, ...], list[_Check]]]:
        # A test that can return early might never reach the changed check.
        return [(names, self.checks(test)) for names, test in self.functions()
                if not any(isinstance(n, (ast.Return, ast.Yield, ast.YieldFrom)) for n in _own_nodes(test))]

    def checks(self, test: ast.FunctionDef | ast.AsyncFunctionDef) -> list[_Check]:
        """Checks that always run: first the ones with an answer to change, and later ones before earlier ones."""
        scope = _Scope(self, test)
        found = []
        for stmt in _always_run(test.body, scope):
            if isinstance(stmt, ast.Assert):
                found.append(scope.check(_compared(stmt), stmt.test))
            elif isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
                name = _called(stmt.value)
                if name == "assertRaises" and len(stmt.value.args) >= 2:
                    found.append(_Check({}, stmt.value.args[0], raises=True))
                elif name in _EQUAL_METHODS or name in _OPPOSITE_METHODS:
                    found.append(scope.check(_compared(stmt.value), stmt.value if name in _OPPOSITE_METHODS else None))
            elif isinstance(stmt, (ast.With, ast.AsyncWith)):
                found += [_Check({}, call.args[0], raises=True) for call in _raises(stmt) if call.args]
        found.reverse()
        return [c for c in found if c.answers] + [c for c in found if not c.answers]

    # --- changing one -----------------------------------------------------------------------

    def contradict(self, check: _Check, rows: set[int] | None, seed: str) -> list[_Edit]:
        """Edits that make the check impossible for code that met the original.

        That is one edit, or one in every row of a table.
        """
        in_table = {row: leaves for row, leaves in check.answers.items() if row is not None}
        edits = []
        for row, leaves in in_table.items():
            if rows is None or not check.rows or row in rows:
                edits += self.change_answer(leaves, random.Random(f"{seed}/{row}"))
        if not in_table and check.answers:
            edits = self.change_answer(check.answers[None], random.Random(seed))
        if edits or check.turned is None:
            return edits
        if check.raises:
            new = _other_exception(check.turned, random.Random(seed))
            return [_Edit(*self.span(check.turned), new)] if new else []
        return [self.turn_around(check.turned)]

    def change_answer(self, leaves: list[_Leaf], rng: random.Random) -> list[_Edit]:
        for leaf in rng.sample(leaves, len(leaves)):
            new = _near_miss(self.text(leaf.node), leaf.tolerance, rng)
            if new is not None:
                return [_Edit(*self.span(leaf.node), new)]
        return []

    def turn_around(self, node: ast.AST) -> _Edit:
        begin, end = self.span(node)
        if isinstance(node, ast.Call) and _called(node) in _OPPOSITE_METHODS and isinstance(node.func, ast.Attribute):
            _, stop = self.span(node.func)
            return _Edit(stop - len(node.func.attr), stop, _OPPOSITE_METHODS[node.func.attr])
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            between = self.span(node.left)[1], self.span(node.comparators[0])[0]
            sign = self.data[slice(*between)].decode("utf-8")
            word = re.fullmatch(r"([\s)]*)(==|!=|<=|>=|<|>|not\s+in|in|is\s+not|is)([\s(]*)", sign)
            if word:
                return _Edit(*between, word[1] + _OPPOSITE_OPERATORS[type(node.ops[0])] + word[3])
        text = self.text(node)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not) and text.startswith("not "):
            return _Edit(begin, begin + len("not "), "")
        simple = isinstance(node, (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Constant))
        return _Edit(begin, end, f"not {text}" if simple else f"not ({text})")


class _Scope:
    """Where the names a test uses get their values."""

    def __init__(self, source: _Source, test: ast.FunctionDef | ast.AsyncFunctionDef):
        self.source = source
        own = list(ast.walk(test))
        self.stores = Counter(n.id for n in own if isinstance(n, ast.Name) and not isinstance(n.ctx, ast.Load))
        self.tables = self._tables(test)
        # Value of each local variable, and for a loop over a literal list, its value in every pass.
        self.local: dict[str, list[ast.expr]] = {}
        for stmt in test.body:
            if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
                self.local[stmt.targets[0].id] = [stmt.value]
            elif isinstance(stmt, ast.For) and _runs(stmt):
                targets = stmt.target.elts if isinstance(stmt.target, ast.Tuple) else [stmt.target]
                for i, target in enumerate(targets):
                    if isinstance(target, ast.Name):
                        self.local[target.id] = [c for row in stmt.iter.elts if (c := _cell(row, i, len(targets)))]
        # Names that are only ever an expected answer, and not an input as well.
        loads = Counter(n.id for n in own if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load))
        expected = Counter(n.id for node in own for side in _compared(node) for n, _ in self._parts(side)
                           if isinstance(n, ast.Name))
        self.only_expected = {name for name, n in expected.items() if n == loads[name]}

    def _tables(self, test: ast.FunctionDef | ast.AsyncFunctionDef) -> list[tuple[list[str], list[ast.expr]]]:
        tables = []
        for call in (d for d in test.decorator_list if _called(d) == "parametrize"):
            if len(call.args) < 2 or any(k.arg == "indirect" for k in call.keywords):
                continue
            names, rows = call.args[:2]
            if isinstance(rows, ast.Name) and self.source.loads[rows.id] == 1:
                found = [s.value for s in self.source.tree.body if isinstance(s, ast.Assign)
                         and len(s.targets) == 1 and isinstance(s.targets[0], ast.Name) and s.targets[0].id == rows.id]
                rows = found[0] if len(found) == 1 else rows
            if not isinstance(rows, (ast.List, ast.Tuple)) or any(isinstance(r, ast.Starred) for r in rows.elts):
                continue
            try:
                value = ast.literal_eval(names)
            except ValueError:
                continue
            listed = [n.strip() for n in value.split(",") if n.strip()] if isinstance(value, str) else list(value)
            tables.append((listed, rows.elts))
        return tables

    def given(self, node: ast.expr) -> bool:
        """Whether this only depends on the row of a table, so that no code under test can change it."""
        names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
        allowed = (ast.Name, ast.Load, ast.Constant, ast.Compare, ast.cmpop, ast.BoolOp, ast.boolop, ast.UnaryOp, ast.unaryop)
        return (all(isinstance(n, allowed) for n in ast.walk(node)) and not names & set(self.stores)
                and all(any(name in listed and self._written(listed.index(name), len(listed), rows)
                            for listed, rows in self.tables) for name in names))

    @staticmethod
    def _written(column: int, columns: int, rows: list[ast.expr]) -> bool:
        """Whether a column of a table holds nothing but constants."""
        try:
            return all((cell := _cell(row, column, columns)) is not None and (ast.literal_eval(cell), True)[1] for row in rows)
        except (ValueError, TypeError):
            return False

    def check(self, sides: list[ast.expr], turned: ast.AST | None) -> _Check:
        answers: dict[int | None, list[_Leaf]] = {}
        for side in sides:
            for node, tolerance in self._parts(side):
                if not isinstance(node, ast.Name):
                    answers.setdefault(None, []).append(_Leaf(node, tolerance))
                elif node.id in self.only_expected and tolerance is None:
                    for row, value in self._values(node.id):
                        answers.setdefault(row, []).extend(
                            _Leaf(n, t) for n, t in self._parts(value) if not isinstance(n, ast.Name))
        return _Check({row: leaves for row, leaves in answers.items() if leaves}, turned,
                      len(self.tables[0][1]) if len(self.tables) == 1 else 0)

    def _values(self, name: str) -> Iterator[tuple[int | None, ast.expr]]:
        if name in self.local and self.stores[name] == 1:
            yield from ((None, value) for value in self.local[name])
        for listed, rows in self.tables:
            if name in listed and not self.stores[name]:
                for i, row in enumerate(rows):
                    cell = _cell(row, listed.index(name), len(listed))
                    if cell is not None:
                        yield i, cell

    def _parts(self, node: ast.expr, tolerance: tuple[float, float] | None = None) -> Iterator[tuple[ast.expr, tuple[float, float] | None]]:
        """Constants and names that ``node`` is or is made of, so that changing one changes its value."""
        if isinstance(node, (ast.Constant, ast.Name)) or (
            isinstance(node, (ast.List, ast.Tuple)) and not node.elts
            or isinstance(node, ast.Dict) and not node.keys
        ):
            yield node, tolerance
        elif isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            for item in node.elts:
                yield from self._parts(item, tolerance)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if key is not None:
                    yield from self._parts(key)
                    yield from self._parts(value, tolerance)
        elif isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            yield from self._parts(node.operand, tolerance)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            yield from self._parts(node.left, tolerance)
            yield from self._parts(node.right, tolerance)
        elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):  # "x" * 3, but no arithmetic
            text, times = node.left, node.right
            if isinstance(text, ast.Constant) and isinstance(text.value, (str, bytes)) and text.value:
                if isinstance(times, ast.Constant) and type(times.value) is int and times.value > 0:
                    yield text, None
        elif isinstance(node, ast.Call):
            name = ast.unparse(node.func)
            if name in self.source.wrappers:
                for arg in [*node.args, *(k.value for k in node.keywords)]:
                    yield from self._parts(arg, tolerance)
            elif name in ("approx", "pytest.approx") and len(node.args) == 1:
                try:
                    allowed = {k.arg: float(ast.literal_eval(k.value)) for k in node.keywords}
                except (ValueError, TypeError):
                    return
                if set(allowed) <= {"rel", "abs"}:
                    yield from self._parts(node.args[0], (allowed.get("rel", 1e-6), allowed.get("abs", 1e-12)))


def _cell(row: ast.expr, column: int, columns: int) -> ast.expr | None:
    """One value of a row in a table."""
    if _called(row) == "param":
        cells = row.args
    elif columns == 1:
        return row
    else:
        cells = row.elts if isinstance(row, (ast.Tuple, ast.List)) else []
    return cells[column] if len(cells) == columns and not any(isinstance(c, ast.Starred) for c in cells) else None


def _compared(node: ast.AST) -> list[ast.expr]:
    """Both sides of a check for equality, or nothing."""
    if isinstance(node, ast.Assert):
        test = node.test
        parts = test.values if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) else [test]
        sides = []
        for part in parts:
            if isinstance(part, ast.Compare) and len(part.ops) == 1:
                right = part.comparators[0]
                if isinstance(part.ops[0], ast.Eq):
                    sides += [part.left, right]
                elif isinstance(part.ops[0], ast.Is) and isinstance(right, ast.Constant) and type(right.value) is bool:
                    sides.append(right)
        return sides
    if _called(node) in _EQUAL_METHODS and len(node.args) >= 2:
        return node.args[:2] if not any(isinstance(a, ast.Starred) for a in node.args) else []
    return []


def _runs(loop: ast.For) -> bool:
    """Whether every pass of a loop runs to its end, and there is at least one."""
    return (isinstance(loop.iter, (ast.List, ast.Tuple)) and bool(loop.iter.elts)
            and not any(isinstance(r, ast.Starred) for r in loop.iter.elts)
            and not any(isinstance(n, (ast.Break, ast.Continue)) for n in _own_nodes(loop)))


_RAISES = {"raises", "assertRaises"}


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")


def _raises(stmt: ast.With | ast.AsyncWith) -> list[ast.Call]:
    return [i.context_expr for i in stmt.items if _called(i.context_expr) in _RAISES]


def _own_nodes(node: ast.AST) -> Iterator[ast.AST]:
    """Everything inside a function, without the functions and classes defined in it."""
    for child in ast.iter_child_nodes(node):
        if not isinstance(child, (*_FUNCTIONS, ast.ClassDef)):
            yield child
            yield from _own_nodes(child)


def _always_run(body: list[ast.stmt], scope: _Scope) -> Iterator[ast.stmt]:
    """Statements that run whatever the code under test does, and not where errors are caught.

    That excludes most loops and branches: another correct fix could take another way through them.
    """
    for stmt in body:
        yield stmt
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            if not any(_called(i.context_expr) in {*_RAISES, "suppress", "warns"} for i in stmt.items):
                yield from _always_run(stmt.body, scope)
        elif isinstance(stmt, ast.If) and scope.given(stmt.test):
            yield from _always_run([*stmt.body, *stmt.orelse], scope)
        elif isinstance(stmt, ast.For) and _runs(stmt):
            yield from _always_run(stmt.body, scope)


def _near_miss(text: str, tolerance: tuple[float, float] | None, rng: random.Random) -> str | None:
    """The source of a constant with one character changed, or None if it can't be done safely."""
    try:
        old = ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None
    if tolerance is not None and type(old) not in (int, float):
        return None
    if type(old) is bool:
        return str(not old)
    if old in ([], (), {}):
        return {list: "[0]", tuple: "(0,)", dict: "{0: 0}"}[type(old)]
    if type(old) not in (int, float, str, bytes):
        return None
    spots = [i for i, c in enumerate(text) if c.isascii() and c.isalnum() and (i == 0 or text[i - 1] != "\\")]
    tries = [(i, c) for i in spots for c in _like(text[i])]
    rng.shuffle(tries)
    for i, char in tries:
        new = _checked(text[:i] + char + text[i + 1:], old, tolerance)
        if new is not None:
            return new
    if isinstance(old, (str, bytes)):  # nothing but punctuation: double a character, or add a space
        for i in rng.sample(range(len(text)), len(text)):
            if text[i] not in "\\\"'" and (i == 0 or text[i - 1] != "\\"):
                new = _checked(text[:i] + text[i] + text[i:], old, None)
                if new is not None:
                    return new
        if not old:
            return _checked(text[:len(text) // 2] + " " + text[len(text) // 2:], old, None)
    return None


def _like(char: str) -> str:
    for group in (string.digits, string.ascii_lowercase, string.ascii_uppercase):
        if char in group:
            return group.replace(char, "")
    return ""


def _checked(text: str, old: object, tolerance: tuple[float, float] | None) -> str | None:
    """``text`` if it is a constant of the same kind that no value can match together with ``old``."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            new = ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, Warning):
        return None
    if type(new) is not type(old) or new == old or new != new:
        return None
    if tolerance is not None:
        # No number may be close enough to both.
        margin = 3 * max(tolerance[0] * max(abs(old), abs(new)), tolerance[1])
        if not abs(new - old) > margin or abs(new - old) == float("inf"):
            return None
    return text


def _other_exception(node: ast.expr, rng: random.Random) -> str | None:
    """The name of a common exception that has nothing to do with the expected ones."""
    names = [getattr(n, "id", "") for n in (node.elts if isinstance(node, ast.Tuple) else [node])]
    known = [e for e in (getattr(builtins, n, None) for n in names) if isinstance(e, type) and issubclass(e, BaseException)]
    for group in (_EXCEPTIONS, _RARE_EXCEPTIONS):
        # An exception of the project's own may be a kind of ValueError. The reference solution and
        # the repeats, which name other exceptions, sort that out.
        broad = any(k in (Exception, BaseException) for k in known)
        free = [e for e in group if broad and group is _RARE_EXCEPTIONS
                or not any(issubclass(e, k) or issubclass(k, e) for k in known)]
        if free:
            return rng.choice(free).__name__
    return None


def pytest_references(source: bytes) -> set[str]:
    """Where a module refers to pytest or to test files: import names and strings."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return set()
    found = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value] if len(node.value) < 200 and " " not in node.value else []
            found |= {n for n in names if n.endswith(".py") and n.rsplit("/", 1)[-1].startswith("test_")}
        else:
            continue
        found |= {n for n in names if n.split(".")[0] in {"pytest", "_pytest", "pluggy"}}
    return found
