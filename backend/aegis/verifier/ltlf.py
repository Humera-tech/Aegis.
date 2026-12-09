"""LTLf evaluator over finite traces: G, F, U, X and ordering patterns."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

from aegis.core.errors import FormulaError

# --------------------------------------------------------------------------- formula AST
#
# Semantics (finite trace s_0 .. s_{n-1}, position i):
#   p          p holds in s_i
#   X f        strong next: i is not the last position and f holds at i+1
#   WX f       weak next: i is the last position, or f holds at i+1
#   f U g      g holds at some j >= i, and f holds at every k in [i, j)
#   f R g      g holds at every j >= i up to and including the first position where f holds
#              (or at every position to the end, if f never holds)
#   G f        f holds at every j >= i                   (= false R f)
#   F f        f holds at some j >= i                    (= true U f)
#   f W g      f U g, or f holds until the end           (= g R (f | g))
#   LAST       i is the last position                    (= WX false)


class Formula:
    """Base class for LTLf formulas. Build them with the helper functions below."""

    def __and__(self, other: "Formula") -> "Formula":
        return And((self, other))

    def __or__(self, other: "Formula") -> "Formula":
        return Or((self, other))

    def __invert__(self) -> "Formula":
        return Not(self)


@dataclass(frozen=True)
class TrueF(Formula):
    def __str__(self) -> str:
        return "true"


@dataclass(frozen=True)
class FalseF(Formula):
    def __str__(self) -> str:
        return "false"


@dataclass(frozen=True)
class Atom(Formula):
    name: str

    def __str__(self) -> str:
        return self.name


@dataclass(frozen=True)
class Not(Formula):
    arg: Formula

    def __str__(self) -> str:
        return f"!{_wrap(self.arg)}"


@dataclass(frozen=True)
class And(Formula):
    args: tuple[Formula, ...]

    def __str__(self) -> str:
        return " & ".join(_wrap(a) for a in self.args)


@dataclass(frozen=True)
class Or(Formula):
    args: tuple[Formula, ...]

    def __str__(self) -> str:
        return " | ".join(_wrap(a) for a in self.args)


@dataclass(frozen=True)
class Implies(Formula):
    left: Formula
    right: Formula

    def __str__(self) -> str:
        return f"{_wrap(self.left)} -> {_wrap(self.right)}"


@dataclass(frozen=True)
class Next(Formula):
    arg: Formula

    def __str__(self) -> str:
        return f"X {_wrap(self.arg)}"


@dataclass(frozen=True)
class WeakNext(Formula):
    arg: Formula

    def __str__(self) -> str:
        return f"WX {_wrap(self.arg)}"


@dataclass(frozen=True)
class Until(Formula):
    left: Formula
    right: Formula

    def __str__(self) -> str:
        return f"({self.left} U {self.right})"


@dataclass(frozen=True)
class Release(Formula):
    left: Formula
    right: Formula

    def __str__(self) -> str:
        return f"({self.left} R {self.right})"


@dataclass(frozen=True)
class WeakUntil(Formula):
    left: Formula
    right: Formula

    def __str__(self) -> str:
        return f"({self.left} W {self.right})"


@dataclass(frozen=True)
class Globally(Formula):
    arg: Formula

    def __str__(self) -> str:
        return f"G({self.arg})"


@dataclass(frozen=True)
class Eventually(Formula):
    arg: Formula

    def __str__(self) -> str:
        return f"F({self.arg})"


@dataclass(frozen=True)
class Last(Formula):
    def __str__(self) -> str:
        return "last"


def _wrap(f: Formula) -> str:
    simple = (Atom, TrueF, FalseF, Last, Globally, Eventually, Until, Release, WeakUntil, Not)
    return str(f) if isinstance(f, simple) else f"({f})"


# Helper constructors (read like the textbook notation).
TRUE, FALSE, LAST = TrueF(), FalseF(), Last()


def atom(name: str) -> Atom:
    return Atom(name)


def G(f: Formula) -> Globally:
    return Globally(f)


def F(f: Formula) -> Eventually:
    return Eventually(f)


def X(f: Formula) -> Next:
    return Next(f)


def WX(f: Formula) -> WeakNext:
    return WeakNext(f)


def U(f: Formula, g: Formula) -> Until:
    return Until(f, g)


def R(f: Formula, g: Formula) -> Release:
    return Release(f, g)


def W(f: Formula, g: Formula) -> WeakUntil:
    return WeakUntil(f, g)


def all_of(*fs: Formula) -> Formula:
    fs = tuple(fs)
    if not fs:
        return TRUE
    return fs[0] if len(fs) == 1 else And(fs)


def any_of(*fs: Formula) -> Formula:
    fs = tuple(fs)
    if not fs:
        return FALSE
    return fs[0] if len(fs) == 1 else Or(fs)


def implies(f: Formula, g: Formula) -> Implies:
    return Implies(f, g)


def atoms(f: Formula) -> set[str]:
    """Names of all atomic propositions used in f."""
    if isinstance(f, Atom):
        return {f.name}
    if isinstance(f, (And, Or)):
        return set().union(*(atoms(a) for a in f.args))
    if isinstance(f, (Not, Next, WeakNext, Globally, Eventually)):
        return atoms(f.arg)
    if isinstance(f, (Implies, Until, Release, WeakUntil)):
        return atoms(f.left) | atoms(f.right)
    return set()


# --------------------------------------------------------------------------- negation normal form
# NNF uses only: TrueF, FalseF, Atom, Lit (negated atom), And, Or, Next, WeakNext, Until, Release.


@dataclass(frozen=True)
class NegAtom(Formula):
    name: str

    def __str__(self) -> str:
        return f"!{self.name}"


def to_nnf(f: Formula, negate: bool = False) -> Formula:
    if isinstance(f, TrueF):
        return FALSE if negate else TRUE
    if isinstance(f, FalseF):
        return TRUE if negate else FALSE
    if isinstance(f, Atom):
        return NegAtom(f.name) if negate else f
    if isinstance(f, NegAtom):
        return Atom(f.name) if negate else f
    if isinstance(f, Not):
        return to_nnf(f.arg, not negate)
    if isinstance(f, And):
        args = tuple(to_nnf(a, negate) for a in f.args)
        return Or(args) if negate else And(args)
    if isinstance(f, Or):
        args = tuple(to_nnf(a, negate) for a in f.args)
        return And(args) if negate else Or(args)
    if isinstance(f, Implies):
        return to_nnf(Or((Not(f.left), f.right)), negate)
    if isinstance(f, Next):
        return WeakNext(to_nnf(f.arg, True)) if negate else Next(to_nnf(f.arg))
    if isinstance(f, WeakNext):
        return Next(to_nnf(f.arg, True)) if negate else WeakNext(to_nnf(f.arg))
    if isinstance(f, Until):
        if negate:
            return Release(to_nnf(f.left, True), to_nnf(f.right, True))
        return Until(to_nnf(f.left), to_nnf(f.right))
    if isinstance(f, Release):
        if negate:
            return Until(to_nnf(f.left, True), to_nnf(f.right, True))
        return Release(to_nnf(f.left), to_nnf(f.right))
    if isinstance(f, Globally):
        return to_nnf(Release(FALSE, f.arg), negate)
    if isinstance(f, Eventually):
        return to_nnf(Until(TRUE, f.arg), negate)
    if isinstance(f, WeakUntil):
        return to_nnf(Release(f.right, Or((f.left, f.right))), negate)
    if isinstance(f, Last):
        return to_nnf(WeakNext(FALSE), negate)
    raise FormulaError(f"unknown formula node: {f!r}")


# --------------------------------------------------------------------------- evaluation

Labels = Sequence[Mapping[str, bool]]


class Evaluator:
    """Evaluates one formula on one finite trace of labelled states.

    Truth values for every sub-formula at every position are computed once, by a backward pass
    (O(|formula| * n)). Missing atoms in a state's labels count as false.
    """

    def __init__(self, formula: Formula, labels: Labels):
        if not labels:
            raise FormulaError("LTLf traces must contain at least one state")
        self.formula = formula
        self.labels = labels
        self.n = len(labels)
        self.nnf = to_nnf(formula)
        self._table: dict[Formula, list[bool]] = {}

    # -- truth tables

    def values(self, f: Formula) -> list[bool]:
        if f in self._table:
            return self._table[f]
        n, L = self.n, self.labels
        if isinstance(f, TrueF):
            v = [True] * n
        elif isinstance(f, FalseF):
            v = [False] * n
        elif isinstance(f, Atom):
            v = [bool(L[i].get(f.name, False)) for i in range(n)]
        elif isinstance(f, NegAtom):
            v = [not L[i].get(f.name, False) for i in range(n)]
        elif isinstance(f, And):
            cols = [self.values(a) for a in f.args]
            v = [all(c[i] for c in cols) for i in range(n)]
        elif isinstance(f, Or):
            cols = [self.values(a) for a in f.args]
            v = [any(c[i] for c in cols) for i in range(n)]
        elif isinstance(f, Next):
            a = self.values(f.arg)
            v = [i < n - 1 and a[i + 1] for i in range(n)]
        elif isinstance(f, WeakNext):
            a = self.values(f.arg)
            v = [i == n - 1 or a[i + 1] for i in range(n)]
        elif isinstance(f, Until):
            a, b = self.values(f.left), self.values(f.right)
            v = [False] * n
            v[n - 1] = b[n - 1]
            for i in range(n - 2, -1, -1):
                v[i] = b[i] or (a[i] and v[i + 1])
        elif isinstance(f, Release):
            a, b = self.values(f.left), self.values(f.right)
            v = [False] * n
            v[n - 1] = b[n - 1]
            for i in range(n - 2, -1, -1):
                v[i] = b[i] and (a[i] or v[i + 1])
        else:
            raise FormulaError(f"not an NNF node: {f!r}")
        self._table[f] = v
        return v

    def holds(self, i: int = 0) -> bool:
        return self.values(self.nnf)[i]

    # -- counterexamples

    def first_violation(self, i: int = 0) -> int | None:
        """The earliest position that makes the formula false at position i (None if it holds).

        Safety parts (G, R) point at the first state where the invariant breaks. Liveness parts
        (F, U whose goal never happens) point at the last state: the trace ended without it.
        """
        if self.holds(i):
            return None
        return self._explain(self.nnf, i)

    def _explain(self, f: Formula, i: int) -> int:
        n = self.n
        while True:
            if isinstance(f, (FalseF, Atom, NegAtom)):
                return i
            if isinstance(f, And):
                return min(self._explain(a, i) for a in f.args if not self.values(a)[i])
            if isinstance(f, Or):
                return max(self._explain(a, i) for a in f.args)
            if isinstance(f, Next):
                if i == n - 1:
                    return i
                f, i = f.arg, i + 1
                continue
            if isinstance(f, WeakNext):
                f, i = f.arg, i + 1
                continue
            if isinstance(f, Until):
                a, b = self.values(f.left), self.values(f.right)
                j = i
                while j < n - 1 and a[j]:  # b[j] is false at every j we pass (else U would hold)
                    j += 1
                return self._explain(f.right if a[j] else f.left, j)
            if isinstance(f, Release):
                a, b = self.values(f.left), self.values(f.right)
                j = i
                while b[j]:  # a[j] is false at every j we pass (else R would hold)
                    j += 1
                return self._explain(f.right, j)
            raise FormulaError(f"cannot explain {f!r}")  # TrueF never fails


def evaluate(formula: Formula, labels: Labels) -> bool:
    """True if the trace satisfies the formula (checked at position 0)."""
    return Evaluator(formula, labels).holds(0)


def first_violation(formula: Formula, labels: Labels) -> int | None:
    return Evaluator(formula, labels).first_violation(0)


def violation_points(formula: Formula, labels: Labels) -> list[int]:
    """Every position that breaks the formula.

    For an invariant G(f) this is every state where f is false. For any other formula only one
    position is meaningful, so this returns [first_violation] (or [] if the formula holds).
    """
    ev = Evaluator(formula, labels)
    if isinstance(formula, Globally):
        body = Evaluator(formula.arg, labels)
        return [i for i in range(ev.n) if not body.holds(i)]
    first = ev.first_violation(0)
    return [] if first is None else [first]
