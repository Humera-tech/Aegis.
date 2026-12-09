# AEGIS data formats: maps, plans, contracts, verification results

This page defines the JSON formats used by the AEGIS backend. Every format is a Pydantic model in
code; the model named in each section is the source of truth. If the two disagree, the code is right
and this page needs updating.

Conventions used everywhere:

- **Coordinates** are `[x, y]` integer pairs. `x` grows to the right (`0 .. width-1`), `y` grows
  **downwards** (`0 .. height-1`). `[0, 0]` is the top-left cell.
- **Movement** is one cell per tick, up/down/left/right (4-connected), never diagonal.
- **Plan steps are 0-based**: "step 4" means `plan.actions[4]`.
- **Trace states are 0-based**; state 0 is the drone before the first action.

---

## 1. Map format (`aegis.core.grid.Grid`)

Sample maps live in `backend/missions/maps/` and load with `load_map("small_field")`.

```json
{
  "name": "small_field",
  "description": "optional free text",
  "width": 8,
  "height": 8,
  "base": [0, 0],
  "start": [0, 0],
  "obstacles": [
    {"id": "O1", "rect": [2, 2, 3, 3]}
  ],
  "restricted_zones": [
    {"id": "R1", "rect": [5, 3, 6, 4]},
    {"id": "HOSPITAL", "cells": [[5, 8], [5, 9]]}
  ],
  "checkpoints": [
    {"id": "C1", "pos": [1, 6]}
  ]
}
```

| field | required | meaning |
|---|---|---|
| `name` | no | Map name (defaults to `"unnamed"`). |
| `description` | no | Free text. |
| `width`, `height` | yes | Grid size in cells (> 0). |
| `base` | yes | Home cell; `return_to_base` actions and the `return_to_base` contract refer to it. |
| `start` | no | Take-off cell; defaults to `base`. |
| `obstacles` | no | List of **regions** the drone must never enter (buildings, towers). |
| `restricted_zones` | no | List of **regions** that are no-fly zones (airport, hospital). |
| `checkpoints` | no | Points to inspect: `{"id": str, "pos": [x, y]}`. |

A **region** has an `id` and exactly one shape:

- `"rect": [x_min, y_min, x_max, y_max]`: inclusive rectangle, or
- `"cells": [[x, y], ...]`: explicit list of cells.

Validation (`MapFormatError` on failure):

- every cell of every region, the base, the start and every checkpoint is inside the grid;
- the base, the start and checkpoints are not inside an obstacle;
- ids are unique across obstacles, zones and checkpoints; no two checkpoints share a cell;
- **unknown keys are rejected**, so a typo like `"obstacle"` causes an error instead of being ignored.

A checkpoint may lie inside a restricted zone. Such a mission cannot satisfy both contracts, which is
useful for adversarial test cases.

Cell types, by priority: `obstacle` > `restricted` > `base` > `checkpoint` > `free`; anything off the
grid is `out_of_bounds`. `Grid.render()` prints an ASCII picture: `B` base, `#` obstacle, `R` zone,
`C` checkpoint, `.` free.

Sample maps:

| file | size | contents |
|---|---|---|
| `small_field.json` | 8x8 | 1 building, 1 no-fly zone, 2 checkpoints. Used by the unit tests. |
| `urban_block.json` | 12x10 | 3 obstacles, airport + hospital zones, 4 checkpoints, base bottom-left. |
| `corridor.json` | 15x5 | Wall with a single gap; far checkpoint is battery-tight with a small battery. |

## 2. Drone / battery model (`aegis.core.state.DroneConfig`)

```json
{"battery_capacity": 100, "initial_battery": null, "move_cost": 1, "inspect_cost": 2}
```

Each move of one cell costs `move_cost` and each inspection costs `inspect_cost`. `initial_battery`
defaults to full capacity. This config belongs to the mission, not the map.

## 3. Plan format (`aegis.core.plan.Plan`)

```json
{
  "actions": [
    {"type": "inspect", "waypoint": [1, 6], "target": "C1"},
    {"type": "move", "waypoint": [7, 6]},
    {"type": "return_to_base", "waypoint": [0, 0]}
  ]
}
```

| action `type` | meaning |
|---|---|
| `move` | Fly to `waypoint`. |
| `inspect` | Fly to `waypoint`, then inspect checkpoint `target` (required). |
| `return_to_base` | Fly to `waypoint`, which must be the base cell. |

**Replay** (`aegis.verifier.trace_builder.build_trace`) is literal and deterministic. Replay never
searches for a path; A* exists only in `repair/`. If the plan flies through a wall, replay records that
and the verifier reports it. Between two waypoints the drone flies the straight segment joining the two
cell centres, and replay uses a **supercover** of that segment: every cell the segment touches is
checked, even a cell it touches at a single corner point.

- **Occupied cells.** The drone occupies one cell per tick and moves horizontally or vertically. These
  occupied cells form a 4-connected staircase of exactly `|dx| + |dy|` cells, which is what the
  battery is charged for. This is the same motion model repair's A* will use.
- **Touched cells.** Where the segment passes exactly through a grid corner (every exact 45° move does),
  it also touches the cell on the other side of that corner. That cell is stored in the state's
  `touched` list. The zone, obstacle and bounds atoms check `position` **and** `touched`.
- **Example.** The move (4,2) → (6,0) occupies (5,2), (5,1), (6,1), (6,0) and also touches (4,1) and
  (5,0). A zone at (4,1) is reported as `step k (move to (6,0)) clips the corner of restricted zone Z at
  (4,1)`.
- **Tests.** `tests/unit/test_trace_builder.py::test_sweep_is_an_exact_supercover` checks this against
  an exact geometric segment/square intersection test.

An inspection only counts if the drone is actually on that checkpoint's cell.

## 4. Contract DSL (`aegis.contracts.templates`, `aegis.contracts.schema.Contract`)

A contract is a JSON object with a `type`, an optional `name` (generated when omitted; names must be
unique within a mission) and an optional `description`. Unknown keys are rejected.

| `type` | parameters | default `name` | meaning |
|---|---|---|---|
| `no_fly_zone` | `zones`: list of zone ids; omit for all zones | `no_fly_zone(R1)` / `no_fly_zone` | Never enter those zones. |
| `obstacle_avoidance` | none | `obstacle_avoidance` | Never enter an obstacle cell or leave the map. |
| `battery_reserve` | `min_percent` (0-100, default 20), `require_return` (default true) | `battery_reserve(20%)` | Battery never drops below the reserve. With `require_return`, the drone can also always fly home along a safe path and still keep the reserve. |
| `waypoint_coverage` | `checkpoints`: list of ids; omit for all | `coverage(C1,C2)` / `coverage` | Every listed checkpoint is inspected. |
| `sequencing` | `order`: list of ≥ 2 distinct ids | `sequence(C1<C2)` | `order[i]` is inspected before `order[i+1]`. Precedence only: it does not force inspection (add `waypoint_coverage` for that). |
| `return_to_base` | none | `return_to_base` | The plan ends at base. |

Example mission contract set:

```json
[
  {"type": "no_fly_zone"},
  {"type": "obstacle_avoidance"},
  {"type": "battery_reserve", "min_percent": 20},
  {"type": "waypoint_coverage"},
  {"type": "sequencing", "order": ["C1", "C2"]},
  {"type": "return_to_base"}
]
```

### Compilation to LTLf (`aegis.contracts.compiler`)

Compilation is deterministic and involves no LLM. A contract that names a zone or checkpoint missing
from the map raises `ContractCompileError`.

| contract | LTLf formula |
|---|---|
| `no_fly_zone` (zones Z1, Z2) | `G(!in_zone:Z1 & !in_zone:Z2)` |
| `no_fly_zone` (all) | `G(!in_restricted)` |
| `obstacle_avoidance` | `G(in_bounds & !in_obstacle)` |
| `battery_reserve` P% | `G(battery_ok:P & can_return:P)` (or `G(battery_ok:P)` without `require_return`) |
| `waypoint_coverage` | `F(inspected:C1) & F(inspected:C2) & ...` |
| `sequencing` [A, B, C] | `(!inspected:B W inspected:A) & (!inspected:C W inspected:B)` |
| `return_to_base` | `F(last & at_base)` |

### Atomic propositions (`aegis.verifier.propositions`)

| atom | true in a state when |
|---|---|
| `in_bounds` | the drone's cell and every `touched` cell are on the map |
| `in_obstacle` | the drone's cell or a `touched` cell is an obstacle |
| `in_restricted` / `in_zone:Z` | the drone's cell or a `touched` cell is in any zone / in zone `Z` |
| `at_base` | the drone is on the base cell |
| `battery_ok:P` | battery ≥ P% of capacity |
| `can_return:P` | battery − (moves home × `move_cost`) ≥ P% of capacity (see below) |
| `inspected:C` | `C` has been inspected at or before this state |
| `inspecting:C` | `C` is inspected in this very state |

#### What `can_return` is, and what it is not

`can_return:P` is a **read-only reachability/distance check used only to label states**.

- **How it works.** `Grid.return_distance(cell)` runs a breadth-first search outward from the base,
  once per map, on the static grid. It returns the number of moves on the shortest path home that
  avoids obstacles and restricted zones. For a cell inside a zone, it uses the shortest obstacle-free
  path, so a zone violation is not reported a second time as a battery violation. If base cannot be
  reached at all, the distance is infinite and the atom is false.
- **The atom.** For each state, the labeler compares `battery − distance × move_cost` with the
  reserve. The result is one true/false value.
- **What it never does.** It never creates, changes, reorders or suggests plan steps, and the path it
  measures is never inserted anywhere. A plan that fails `battery_reserve` is reported with a
  counterexample, exactly like any other contract. Changing the plan is the job of `repair/`, which is
  a separate module.

### LTLf semantics (`aegis.verifier.ltlf`)

Operators are evaluated over the finite trace `s_0 .. s_{n-1}`: `!`, `&`, `|`, `->`, `X` (strong next:
false at the last state), `WX` (weak next: true at the last state), `U`, `R`, `W` (weak until), `G`, `F`
and `last`.

## 5. Verification result (`aegis.verifier.result.VerificationResult`)

`Verifier(grid, contracts, drone).verify(plan)` returns:

```json
{
  "passed": false,
  "checks": [
    {"name": "no_fly_zone(R1)", "type": "no_fly_zone", "formula": "G(!in_zone:R1)", "passed": false}
  ],
  "violations": [
    {
      "contract_name": "no_fly_zone(R1)",
      "contract_type": "no_fly_zone",
      "formula": "G(!in_zone:R1)",
      "step_index": 2,
      "trace_index": 16,
      "state": {"index": 16, "step": 2, "position": [6, 4], "touched": [], "battery": 82.0,
                "inspected": ["C1", "C2"], "status": "moving", "inspecting": null},
      "reason": "step 2 (move to (6,0)) enters restricted zone R1 at (6,4)",
      "blamed_action": {"type": "move", "waypoint": [6, 0], "target": null},
      "trace_prefix": [[0, 0], [0, 1], "...", [6, 4]]
    }
  ],
  "steps": [
    {"index": 0, "action": {"...": "..."}, "safe": true,  "violated_by": []},
    {"index": 2, "action": {"...": "..."}, "safe": false, "violated_by": ["no_fly_zone(R1)"]}
  ],
  "safe_steps": [0, 1, 3],
  "unsafe_steps": [2],
  "trace": {"states": ["..."]}
}
```

- **One counterexample per broken contract.** It points at the **first** violating state.
- **`step_index`** is the plan step to blame. It is `null` when no single step is wrong: for example,
  a checkpoint that is never inspected (a step is missing) or an initial state that already breaks a
  rule.
- **`steps` / `safe_steps` / `unsafe_steps`**: a step is unsafe if any of its states breaks an invariant
  (`G`), it is the step a non-invariant counterexample points at (sequencing, return to base), or it
  has a structural problem. Every other step is safe, and repair keeps safe steps locked.
- **Structural problems** are reported with `contract_name = "well_formed"`, whatever contracts the
  mission has:
  - a waypoint off the map;
  - an `inspect` of an unknown checkpoint, or at a waypoint other than the checkpoint's cell;
  - a `return_to_base` whose waypoint is not the base.
- **Violations are sorted by `trace_index`.**
- **Mid-mission re-checks:** `verify(plan, initial=state, first_step=k)` re-verifies the rest of a
  plan from mid-mission. Step numbers stay those of the original plan.
