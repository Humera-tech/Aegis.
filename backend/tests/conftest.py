"""Shared pytest fixtures: the small_field map (see tests/helpers.py for plan helpers)."""

from __future__ import annotations

import pytest

from aegis.core.grid import Grid, load_map

# small_field (x to the right, y down):
#
#      x 0 1 2 3 4 5 6 7
#   y0   B . . . . . . .
#   y1   . . . . . . . .
#   y2   . . # # . . . .      # = obstacle O1  rect [2,2,3,3]
#   y3   . . # # . R R .      R = zone R1      rect [5,3,6,4]
#   y4   . . . . . R R .
#   y5   . . . . . . . .
#   y6   . C . . . . C .      C1 = (1,6), C2 = (6,6)
#   y7   . . . . . . . .


@pytest.fixture
def grid() -> Grid:
    return load_map("small_field")
