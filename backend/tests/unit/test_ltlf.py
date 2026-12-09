"""Unit tests: G, F, U evaluator."""

from __future__ import annotations

import random

import pytest

from aegis.core.errors import FormulaError
from aegis.verifier.ltlf import (
    FALSE,
    LAST,
    TRUE,
    And,
    Atom,
    Eventually,
    F,
    Formula,
    G,
    Globally,
    Implies,
    Last,
    Next,
    Not,
    Or,
    R,
    Release,
    U,
    Until,
    W,
    WeakNext,
    WeakUntil,
    WX,
    X,
    atom,
    atoms,
    evaluate,
    first_violation,
    to_nnf,
    violation_points,
)

p, q = atom("p"), atom("q")


def tr(*states: str) -> list[dict[str, bool]]:
    """tr("p", "pq", "") -> three states: {p}, {p,q}, {}."""
    return [{"p": "p" in s, "q": "q" in s} for s in states]


# ----------------------------------------------------------------------------- operators


@pytest.mark.parametrize(
    "formula, trace, expected",
    [
        (p, tr("p", ""), True),
        (p, tr("", "p"), False),
        (~p, tr(""), True),
        (p & q, tr("pq"), True),
        (p | q, tr("q"), True),
        (Implies(p, q), tr(""), True),
        (G(p), tr("p", "p", "p"), True),
        (G(p), tr("p", "", "p"), False),
        (F(q), tr("", "", "q"), True),
        (F(q), tr("", "", ""), False),
        (X(p), tr("", "p"), True),
        (X(p), tr("p"), False),       # strong next fails at the last state
        (WX(p), tr("p"), True),       # weak next holds at the last state
        (U(p, q), tr("p", "p", "q"), True),
        (U(p, q), tr("p", "", "q"), False),
        (U(p, q), tr("p", "p", "p"), False),  # q never happens
        (U(p, q), tr("q"), True),
        (W(p, q), tr("p", "p", "p"), True),   # weak until: q may never happen
        (W(p, q), tr("p", "", "q"), False),
        (R(p, q), tr("q", "pq", ""), True),
        (R(p, q), tr("q", "q", ""), False),
        (R(FALSE, q), tr("q", "q"), True),
        (F(LAST & p), tr("", "p"), True),
        (F(LAST & p), tr("p", ""), False),
        (G(F(p)), tr("", "p", "", "p"), True),
        (G(F(p)), tr("p", ""), False),
        (TRUE, tr(""), True),
        (FALSE, tr(""), False),
    ],
)
def test_operator_semantics(formula, trace, expected):
    assert evaluate(formula, trace) is expected


def test_missing_atoms_are_false():
    assert evaluate(G(~atom("never_labelled")), [{}, {}]) is True


def test_empty_trace_is_an_error():
    with pytest.raises(FormulaError):
        evaluate(p, [])


def test_atoms_and_printing():
    f = G(~atom("in_zone:R1") & atom("battery_ok:20")) & F(atom("at_base"))
    assert atoms(f) == {"in_zone:R1", "battery_ok:20", "at_base"}
    assert str(G(~p)) == "G(!p)"
    assert str(W(~q, p)) == "(!q W p)"
    assert str(F(LAST & p)) == "F(last & p)"


def test_nnf_pushes_negation_to_atoms():
    nnf = to_nnf(Not(G(p & X(q))))
    text = str(nnf)
    assert "!p" in text and "!q" in text
    assert "!(" not in text and "!G" not in text


# ----------------------------------------------------------------------------- counterexample positions


@pytest.mark.parametrize(
    "formula, trace, expected",
    [
        (G(p), tr("p", "p", "", ""), 2),                  # first state where the invariant breaks
        (G(p), tr("p", "p"), None),
        (F(q), tr("", "", ""), 2),                        # never happened -> end of trace
        (U(p, q), tr("p", "", "q"), 1),                   # p broke before q arrived
        (U(p, q), tr("p", "p"), 1),                       # q never arrived
        (W(~q, p), tr("", "q", "p"), 1),                  # q happened before p
        (W(~q, p), tr("", "", ""), None),
        (G(p) & G(q), tr("pq", "p", ""), 1),              # earliest failing conjunct
        (F(LAST & p), tr("p", "p", ""), 2),
        (X(p), tr("p"), 0),
        (X(X(p)), tr("p", "p", ""), 2),
        (G(Implies(p, X(q))), tr("p", "q", "p"), 2),      # p at the end with no next state
    ],
)
def test_first_violation(formula, trace, expected):
    assert first_violation(formula, trace) == expected


def test_violation_points_lists_every_broken_state_of_an_invariant():
    assert violation_points(G(p), tr("p", "", "p", "", "")) == [1, 3, 4]
    assert violation_points(F(q), tr("", "")) == [1]
    assert violation_points(F(q), tr("", "q")) == []


# ----------------------------------------------------------------------------- brute-force cross-check


def naive(f: Formula, t: list[dict[str, bool]], i: int = 0) -> bool:
    """Direct transcription of the LTLf definitions, used only to check the fast evaluator."""
    n = len(t)
    if f == TRUE:
        return True
    if f == FALSE:
        return False
    if isinstance(f, Last):
        return i == n - 1
    if isinstance(f, Atom):
        return t[i].get(f.name, False)
    if isinstance(f, Not):
        return not naive(f.arg, t, i)
    if isinstance(f, And):
        return all(naive(a, t, i) for a in f.args)
    if isinstance(f, Or):
        return any(naive(a, t, i) for a in f.args)
    if isinstance(f, Implies):
        return (not naive(f.left, t, i)) or naive(f.right, t, i)
    if isinstance(f, Next):
        return i + 1 < n and naive(f.arg, t, i + 1)
    if isinstance(f, WeakNext):
        return i + 1 >= n or naive(f.arg, t, i + 1)
    if isinstance(f, Globally):
        return all(naive(f.arg, t, j) for j in range(i, n))
    if isinstance(f, Eventually):
        return any(naive(f.arg, t, j) for j in range(i, n))
    if isinstance(f, Until):
        return any(naive(f.right, t, j) and all(naive(f.left, t, k) for k in range(i, j)) for j in range(i, n))
    if isinstance(f, Release):  # not (!a U !b)
        return not any(
            (not naive(f.right, t, j)) and all(not naive(f.left, t, k) for k in range(i, j)) for j in range(i, n)
        )
    if isinstance(f, WeakUntil):
        return naive(Until(f.left, f.right), t, i) or all(naive(f.left, t, j) for j in range(i, n))
    raise AssertionError(f)


def random_formula(rng: random.Random, depth: int) -> Formula:
    if depth == 0:
        return rng.choice([p, q, atom("r"), TRUE, FALSE, LAST])
    a = random_formula(rng, depth - 1)
    b = random_formula(rng, depth - 1)
    return rng.choice(
        [Not(a), a & b, a | b, Implies(a, b), X(a), WX(a), G(a), F(a), U(a, b), R(a, b), W(a, b), a]
    )


def test_fast_evaluator_matches_definitions_on_random_formulas():
    rng = random.Random(1234)
    for _ in range(2000):
        f = random_formula(rng, rng.randint(1, 3))
        t = [{k: rng.random() < 0.5 for k in "pqr"} for _ in range(rng.randint(1, 6))]
        expected = naive(f, t)
        assert evaluate(f, t) is expected, f"{f} on {t}"
        k = first_violation(f, t)
        if expected:
            assert k is None
        else:
            assert k is not None and 0 <= k < len(t)


def random_state_formula(rng: random.Random, depth: int) -> Formula:
    """Propositional (no temporal operators): the shape of every contract invariant body."""
    if depth == 0:
        return rng.choice([p, q, atom("r")])
    a, b = random_state_formula(rng, depth - 1), random_state_formula(rng, depth - 1)
    return rng.choice([Not(a), a & b, a | b, Implies(a, b)])


def test_first_violation_is_where_an_invariant_first_breaks_random():
    rng = random.Random(99)
    for _ in range(500):
        body = random_state_formula(rng, 2)
        t = [{k: rng.random() < 0.6 for k in "pqr"} for _ in range(rng.randint(1, 8))]
        broken = [j for j in range(len(t)) if not naive(body, t, j)]
        assert first_violation(G(body), t) == (broken[0] if broken else None)
        assert violation_points(G(body), t) == broken
