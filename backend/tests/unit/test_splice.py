"""Unit tests: splice keeps locked steps and rejects anything that changes them."""

from __future__ import annotations

import pytest

from aegis.core.errors import SpliceRejected
from aegis.core.plan import PlanSource
from aegis.repair.splice import lcs_length, preserved_locked_steps, splice
from tests.helpers import inspect, move, plan, rtb

P = plan(move(1, 0), move(2, 0), move(3, 0), inspect("C1", 1, 6), move(5, 0), rtb())


def test_replace_window_and_renumber():
    r = splice(P, 1, 3, [move(9, 9)], locked=[0, 3, 4, 5])
    assert [a.waypoint for a in r.plan.actions] == [(1, 0), (9, 9), (1, 6), (5, 0), (0, 0)]
    assert r.origins == [0, None, 3, 4, 5]
    assert r.locked_map == {0: 0, 3: 2, 4: 3, 5: 4}
    assert r.window == (1, 2) and r.plan.source == PlanSource.REPAIR


def test_insertion_and_append():
    r = splice(P, 3, 3, [move(7, 7), move(8, 8)], locked=range(6))
    assert len(r.plan) == 8 and r.plan.actions[3].waypoint == (7, 7) and r.locked_map[3] == 5
    r = splice(P, 6, 6, [rtb()], locked=range(6))
    assert r.plan.actions[-1] == rtb() and r.origins[-1] is None


def test_unchanged_window_step_keeps_its_origin():
    r = splice(P, 2, 3, [move(3, 1), move(3, 0)], locked=[0, 1, 3, 4, 5])
    assert r.origins == [0, 1, None, 2, 3, 4, 5]


def test_locked_step_inside_window_must_survive():
    ok = splice(P, 2, 5, [inspect("C1", 1, 6), move(4, 4), move(5, 0)], locked=[0, 1, 3, 5])
    assert ok.locked_map[3] == 2


@pytest.mark.parametrize(
    "replacement, message",
    [
        ([move(4, 4), move(5, 0)], "locked step 3 (inspect C1 at (1,6)) was changed or removed"),
        ([inspect("C1", 1, 5), move(5, 0)], "was changed or removed"),
        ([move(5, 0), inspect("C1", 1, 6)], None),  # fine: step 4 is unlocked
    ],
)
def test_changed_or_removed_locked_step_is_rejected(replacement, message):
    if message is None:
        assert splice(P, 2, 5, replacement, locked=[0, 1, 3, 5])
        return
    with pytest.raises(SpliceRejected, match=message.replace("(", r"\(").replace(")", r"\)")):
        splice(P, 2, 5, replacement, locked=[0, 1, 3, 5])


def test_reordered_locked_steps_are_rejected():
    with pytest.raises(SpliceRejected, match="moved out of order"):
        splice(P, 2, 5, [move(5, 0), inspect("C1", 1, 6), move(3, 0)], locked=[0, 1, 2, 3, 5])


def test_bad_window_or_lock_indices_are_rejected():
    with pytest.raises(SpliceRejected):
        splice(P, 4, 2, [], locked=[])
    with pytest.raises(SpliceRejected):
        splice(P, 0, 1, [], locked=[17])


def test_preservation_counts_only_locked_steps_in_order():
    final = plan(move(1, 0), move(9, 9), move(3, 0), inspect("C1", 1, 6), rtb())
    assert lcs_length(P.actions, final.actions) == 4
    assert preserved_locked_steps(P, [0, 2, 3, 4, 5], final) == 4   # step 4 (move (5,0)) is gone
    assert preserved_locked_steps(P, [1], final) == 0                # step 1 was replaced
