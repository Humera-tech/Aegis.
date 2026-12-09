"""2D grid world: free, obstacle, restricted, checkpoint and base cells."""

from __future__ import annotations

import json
from collections import deque
from enum import Enum
from pathlib import Path
from typing import Iterable

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, ValidationError, model_validator

from aegis.core.errors import MapFormatError

# A cell coordinate (x, y). x grows to the right (0..width-1), y grows downwards (0..height-1).
# In JSON a position is written as a two-element list: [x, y].
Position = tuple[int, int]

# Default folder holding the sample maps (backend/missions/maps).
MAPS_DIR = Path(__file__).resolve().parents[2] / "missions" / "maps"

INF = float("inf")


class CellType(str, Enum):
    FREE = "free"
    OBSTACLE = "obstacle"
    RESTRICTED = "restricted"
    CHECKPOINT = "checkpoint"
    BASE = "base"
    OUT_OF_BOUNDS = "out_of_bounds"


class Region(BaseModel):
    """A named set of cells, given either as an explicit cell list or as an inclusive rectangle."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    cells: list[Position] | None = None
    rect: tuple[int, int, int, int] | None = Field(
        default=None, description="Inclusive rectangle [x_min, y_min, x_max, y_max]."
    )

    @model_validator(mode="after")
    def _exactly_one_shape(self) -> "Region":
        if (self.cells is None) == (self.rect is None):
            raise ValueError(f"region {self.id!r}: give exactly one of 'cells' or 'rect'")
        if self.rect is not None:
            x0, y0, x1, y1 = self.rect
            if x0 > x1 or y0 > y1:
                raise ValueError(f"region {self.id!r}: rect must be [x_min, y_min, x_max, y_max]")
        if self.cells is not None and not self.cells:
            raise ValueError(f"region {self.id!r}: 'cells' must not be empty")
        return self

    def cell_set(self) -> frozenset[Position]:
        if self.cells is not None:
            return frozenset(tuple(c) for c in self.cells)
        x0, y0, x1, y1 = self.rect  # type: ignore[misc]
        return frozenset((x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1))


class Checkpoint(BaseModel):
    """A location the drone may be asked to inspect."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    pos: Position


class Grid(BaseModel):
    """The 2D world. Loaded from the JSON map format documented in docs/contract_dsl.md.

    Grids are treated as immutable: runtime changes (new obstacle, closed zone) produce a new
    Grid through `with_obstacle` / `with_restricted_zone`.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = "unnamed"
    description: str = ""
    width: int = Field(gt=0)
    height: int = Field(gt=0)
    base: Position
    start: Position | None = Field(default=None, description="Take-off cell; defaults to base.")
    obstacles: list[Region] = Field(default_factory=list)
    restricted_zones: list[Region] = Field(default_factory=list)
    checkpoints: list[Checkpoint] = Field(default_factory=list)

    # Lookup tables built once after validation.
    _obstacle_cells: dict[Position, str] = PrivateAttr(default_factory=dict)
    _zone_cells: dict[Position, tuple[str, ...]] = PrivateAttr(default_factory=dict)
    _checkpoint_by_id: dict[str, Checkpoint] = PrivateAttr(default_factory=dict)
    _checkpoint_by_pos: dict[Position, str] = PrivateAttr(default_factory=dict)
    _return_dist: dict[Position, int] | None = PrivateAttr(default=None)

    @model_validator(mode="after")
    def _validate_world(self) -> "Grid":
        errors: list[str] = []

        def check_in_bounds(what: str, p: Position) -> None:
            if not self.in_bounds(p):
                errors.append(f"{what} {list(p)} is outside the {self.width}x{self.height} grid")

        check_in_bounds("base", self.base)
        if self.start is not None:
            check_in_bounds("start", self.start)

        ids: set[str] = set()
        for kind, regions in (("obstacle", self.obstacles), ("restricted zone", self.restricted_zones)):
            for r in regions:
                if r.id in ids:
                    errors.append(f"duplicate id {r.id!r}")
                ids.add(r.id)
                for c in sorted(r.cell_set()):
                    check_in_bounds(f"{kind} {r.id} cell", c)
        for cp in self.checkpoints:
            if cp.id in ids:
                errors.append(f"duplicate id {cp.id!r}")
            ids.add(cp.id)
            check_in_bounds(f"checkpoint {cp.id}", cp.pos)

        obstacle_cells: dict[Position, str] = {}
        for r in self.obstacles:
            for c in r.cell_set():
                obstacle_cells.setdefault(c, r.id)
        zone_cells: dict[Position, list[str]] = {}
        for r in self.restricted_zones:
            for c in r.cell_set():
                zone_cells.setdefault(c, []).append(r.id)

        for what, p in (("base", self.base), ("start", self.start)):
            if p is not None and p in obstacle_cells:
                errors.append(f"{what} {list(p)} is inside obstacle {obstacle_cells[p]}")
        for cp in self.checkpoints:
            if cp.pos in obstacle_cells:
                errors.append(f"checkpoint {cp.id} {list(cp.pos)} is inside obstacle {obstacle_cells[cp.pos]}")
        positions = [cp.pos for cp in self.checkpoints]
        if len(set(positions)) != len(positions):
            errors.append("two checkpoints share the same cell")

        if errors:
            raise ValueError("; ".join(errors))
        return self

    def model_post_init(self, __context) -> None:
        obstacle_cells: dict[Position, str] = {}
        for r in self.obstacles:
            for c in r.cell_set():
                obstacle_cells.setdefault(c, r.id)
        zone_cells: dict[Position, list[str]] = {}
        for r in self.restricted_zones:
            for c in r.cell_set():
                zone_cells.setdefault(c, []).append(r.id)
        self._obstacle_cells = obstacle_cells
        self._zone_cells = {c: tuple(z) for c, z in zone_cells.items()}
        self._checkpoint_by_id = {cp.id: cp for cp in self.checkpoints}
        self._checkpoint_by_pos = {cp.pos: cp.id for cp in self.checkpoints}
        self._return_dist = None

    # ------------------------------------------------------------------ loading

    @classmethod
    def from_dict(cls, data: dict) -> "Grid":
        try:
            return cls.model_validate(data)
        except ValidationError as exc:
            raise MapFormatError(f"invalid map: {exc}") from exc

    @classmethod
    def from_json_file(cls, path: str | Path) -> "Grid":
        path = Path(path)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise MapFormatError(f"map file not found: {path}") from exc
        except json.JSONDecodeError as exc:
            raise MapFormatError(f"map file {path} is not valid JSON: {exc}") from exc
        return cls.from_dict(data)

    # ------------------------------------------------------------------ queries

    @property
    def start_position(self) -> Position:
        return self.start if self.start is not None else self.base

    def in_bounds(self, p: Position) -> bool:
        return 0 <= p[0] < self.width and 0 <= p[1] < self.height

    def is_obstacle(self, p: Position) -> bool:
        return p in self._obstacle_cells

    def obstacle_at(self, p: Position) -> str | None:
        return self._obstacle_cells.get(p)

    def zones_at(self, p: Position) -> tuple[str, ...]:
        """Ids of all restricted zones covering cell p (empty if none)."""
        return self._zone_cells.get(p, ())

    def is_restricted(self, p: Position) -> bool:
        return p in self._zone_cells

    def is_base(self, p: Position) -> bool:
        return p == self.base

    def checkpoint_at(self, p: Position) -> str | None:
        return self._checkpoint_by_pos.get(p)

    def checkpoint(self, checkpoint_id: str) -> Checkpoint | None:
        return self._checkpoint_by_id.get(checkpoint_id)

    @property
    def zone_ids(self) -> list[str]:
        return [z.id for z in self.restricted_zones]

    @property
    def checkpoint_ids(self) -> list[str]:
        return [c.id for c in self.checkpoints]

    def cell_type(self, p: Position) -> CellType:
        """The single most important type of a cell (obstacle > restricted > base > checkpoint)."""
        if not self.in_bounds(p):
            return CellType.OUT_OF_BOUNDS
        if self.is_obstacle(p):
            return CellType.OBSTACLE
        if self.is_restricted(p):
            return CellType.RESTRICTED
        if self.is_base(p):
            return CellType.BASE
        if self.checkpoint_at(p) is not None:
            return CellType.CHECKPOINT
        return CellType.FREE

    def neighbors(self, p: Position) -> list[Position]:
        """In-bounds 4-connected neighbours (the drone moves one cell up/down/left/right per tick)."""
        x, y = p
        cand = [(x + 1, y), (x - 1, y), (x, y + 1), (x, y - 1)]
        return [c for c in cand if self.in_bounds(c)]

    def is_passable(self, p: Position) -> bool:
        """Safe to fly through: in bounds, not an obstacle, not in any restricted zone."""
        return self.in_bounds(p) and not self.is_obstacle(p) and not self.is_restricted(p)

    # ------------------------------------------------------------------ return-to-base distance

    def return_distance(self, p: Position) -> float:
        """Number of moves from p back to base, following a shortest safe path.

        The path avoids obstacles and restricted zones. Cells that can only reach base through a
        restricted zone (e.g. cells inside a zone) fall back to the shortest obstacle-free path,
        so the battery check does not double-report a zone violation. Returns INF if base is
        unreachable (out of bounds, inside an obstacle, or walled off).
        This is breadth-first search over the static map, computed once per grid; it is not used
        to build plans.
        """
        if self._return_dist is None:
            strict = self._bfs_from_base(lambda c: self.is_passable(c) or self.is_base(c))
            relaxed = self._bfs_from_base(lambda c: self.in_bounds(c) and not self.is_obstacle(c))
            self._return_dist = {**relaxed, **strict}
        return self._return_dist.get(p, INF)

    def _bfs_from_base(self, passable) -> dict[Position, int]:
        dist = {self.base: 0}
        queue = deque([self.base])
        while queue:
            cur = queue.popleft()
            for n in self.neighbors(cur):
                if n not in dist and passable(n):
                    dist[n] = dist[cur] + 1
                    queue.append(n)
        return dist

    # ------------------------------------------------------------------ runtime changes

    def with_obstacle(self, region: Region) -> "Grid":
        """A copy of this grid with one more obstacle region (used for mid-mission events)."""
        data = self.model_dump()
        return Grid.from_dict({**data, "obstacles": [*data["obstacles"], region.model_dump()]})

    def with_restricted_zone(self, region: Region) -> "Grid":
        """A copy of this grid with one more restricted zone (e.g. a zone closed mid-mission)."""
        data = self.model_dump()
        return Grid.from_dict({**data, "restricted_zones": [*data["restricted_zones"], region.model_dump()]})

    def without_restricted_zone(self, zone_id: str) -> "Grid":
        """A copy of this grid with restricted zone `zone_id` removed (a zone opened mid-mission)."""
        if zone_id not in self.zone_ids:
            raise ValueError(f"there is no restricted zone {zone_id!r} to remove")
        data = self.model_dump()
        zones = [z for z in data["restricted_zones"] if z["id"] != zone_id]
        return Grid.from_dict({**data, "restricted_zones": zones})

    # ------------------------------------------------------------------ display

    def render(self, path: Iterable[Position] = ()) -> str:
        """ASCII picture for debugging: B base, # obstacle, R restricted, C checkpoint, * path."""
        on_path = set(path)
        symbol = {
            CellType.FREE: ".",
            CellType.OBSTACLE: "#",
            CellType.RESTRICTED: "R",
            CellType.BASE: "B",
            CellType.CHECKPOINT: "C",
        }
        rows = []
        for y in range(self.height):
            row = []
            for x in range(self.width):
                t = self.cell_type((x, y))
                ch = symbol[t]
                if (x, y) in on_path and t in (CellType.FREE, CellType.RESTRICTED, CellType.OBSTACLE):
                    ch = "*" if t == CellType.FREE else "!"
                row.append(ch)
            rows.append("".join(row))
        return "\n".join(rows)


def load_map(name_or_path: str | Path) -> Grid:
    """Load a map by file path, or by name from backend/missions/maps (".json" optional)."""
    p = Path(name_or_path)
    if not p.exists():
        p = MAPS_DIR / (p.name if p.suffix == ".json" else f"{p.name}.json")
    return Grid.from_json_file(p)
