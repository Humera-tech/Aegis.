# AEGIS backend API: guide for the frontend

This guide covers how to run the backend on your machine and use every endpoint. You don't need Ollama or an API key: **fake mode** answers every LLM call with built-in replies.

- Base URL: `http://127.0.0.1:8000`
- Interactive docs (try every endpoint in the browser): **http://127.0.0.1:8000/docs**
- Machine-readable spec: [`docs/openapi.json`](openapi.json). It is generated from `api/schemas.py`, which is the single source of truth, and it includes the WebSocket message schemas (`WSMessage`, `WS*`).

All examples below are real responses from the server in fake mode. Long arrays are trimmed and marked `…`.

---

## 1. Install and run

You need **Python 3.13**. Run everything from the `backend/` folder.

**Windows (PowerShell)**

```powershell
cd backend
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env        # then edit .env: LLM_PROVIDER=fake
uvicorn api.main:app --reload --port 8000
```

**macOS / Linux**

```bash
cd backend
python3.13 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env               # then edit .env: LLM_PROVIDER=fake
uvicorn api.main:app --reload --port 8000
```

When the server says `Uvicorn running on http://127.0.0.1:8000`, open http://127.0.0.1:8000/docs.

Next time you only need to activate the venv and run the `uvicorn` command again. The database is a single file, `backend/data/aegis.db`, created automatically. Delete it to start fresh.

### `.env` settings

| Variable | Default | Meaning |
|---|---|---|
| `LLM_PROVIDER` | `ollama` | **Set to `fake`** for fake mode: built-in canned replies, no Ollama, no key. |
| `FRONTEND_ORIGIN` | `http://localhost:5173` | Origins allowed by CORS (your Vite dev server). Separate several with commas. |
| `DATABASE_URL` | `sqlite:///data/aegis.db` | Relative SQLite paths are relative to `backend/`. |
| `SIM_TICK_DELAY_MS` | `200` | Default pause between simulated ticks, so you can watch the drone move. |
| `SIM_SEED` | `0` | Default random seed for runs. |

`GET /health` tells you whether fake mode is on.

### What fake mode does

Fake mode plays the LLM's part with fixed rules. The real verifier, repair and simulator still run.

- **Contracts:** obstacle avoidance; no-fly for all zones; a battery reserve of 20%, or whatever "NN%" the instruction says; coverage of the checkpoints the instruction names; an order if the instruction uses a word like "then"; and return to base.
- **Plan:** deliberately naive, with straight lines between checkpoints. On `small_field` the way home clips zone R1 and obstacle O1, so you get to see a failed verification and then a repair.
- **Repair:** returns exactly the steps that the repair task asks for.

It works on all three sample maps.

---

## 2. The happy path, in order

```
POST /missions                               create (status: draft)
POST /missions/{id}/contracts/extract        LLM proposes contracts (unconfirmed)
PUT  /missions/{id}/contracts                (optional) operator edits them
POST /missions/{id}/contracts/confirm        operator confirms       -> contracts_confirmed
POST /missions/{id}/plan                     LLM writes plan v1       -> planned
POST /missions/{id}/verify                   verifier: passed? counterexamples, unsafe steps
POST /missions/{id}/repair                   only if verify failed: plan v2 -> verified
POST /missions/{id}/execute                  start a run              -> run_id (202)
WS   /ws/runs/{run_id}                       live: states, events, detections, repairs ... outcome
GET  /runs/{run_id}                          final result and metrics
```

These rules are enforced. Your UI should mirror them:

- Plan, verify, repair and execute answer **409** until the contracts are confirmed.
- Editing the contracts after confirming makes them unconfirmed again, so those endpoints answer 409 until you confirm again.
- Execute answers **409** unless the current plan passes verification. Call verify, then repair if needed.

Mission `status` moves through these values: `draft` → `contracts_confirmed` → `planned` → `verified` → `executing` → `completed` (or `aborted` if the drone returned early or is holding). Editing contracts sets it back to `draft`.

---

## 3. Errors (every endpoint)

```json
{ "error": "mission_not_found", "message": "no mission with id 'nope'", "details": { "id": "nope" } }
```

| Status | `error` codes | When |
|---|---|---|
| 404 | `mission_not_found`, `map_not_found`, `scenario_not_found`, `run_not_found`, `plan_not_found`, `not_found` | Unknown id or route |
| 409 | `contracts_not_confirmed`, `contracts_changed` | Contracts not confirmed, or edited since confirming. `details.confirm_with` says which call fixes it. |
| 409 | `plan_not_ready` | No plan yet, or the current plan fails verification (when executing) |
| 422 | `invalid_request` | Body, path or query didn't validate. `details.errors[]` has `loc`, `msg` and `type`. |
| 422 | `invalid_input` | Well-formed but not usable: unknown zone id in a contract, duplicate contract names, a scenario for another map, `tick_delay_ms` too large |
| 502 | `llm_failed`, `llm_unavailable` | The LLM gave no usable answer after its retries. `details.attempts[]` holds every attempt. |
| 500 | `internal_error` | Bug: please report it |

Example 422:

```json
{
  "error": "invalid_request",
  "message": "the request did not validate",
  "details": { "errors": [ { "type": "missing", "loc": ["body", "instruction"], "msg": "Field required" } ] }
}
```

Example 409, after editing contracts that were already confirmed:

```json
{
  "error": "contracts_changed",
  "message": "mission 6d47fbd4cfac: contracts changed after they were confirmed; they must be confirmed again with POST /missions/6d47fbd4cfac/contracts/confirm",
  "details": { "confirm_with": "POST /missions/6d47fbd4cfac/contracts/confirm" }
}
```

Example 502 (`details.attempts`, one per LLM call):

```json
{
  "error": "llm_failed",
  "message": "No valid contracts after 3 attempts; last problem (schema): invalid contract set: …",
  "details": { "attempts": [
    { "attempt": 1, "timestamp": "…", "provider": "fake", "model": "fake-model", "latency_s": 0.0,
      "ok": false, "error_kind": "json", "error": "the answer is not valid JSON (…)", "raw_text": "not json" },
    "…"
  ] }
}
```

---

## 4. Coordinates and the map

- The grid is `width` × `height` cells.
- Positions are `[x, y]`: x grows to the right, y grows **downwards**, and `[0, 0]` is the top-left cell.
- A region is either `rect: [x_min, y_min, x_max, y_max]` (inclusive) or `cells: [[x, y], …]`.
- The drone flies in straight lines between waypoints, one cell per tick.

---

## 5. Endpoints

### `GET /health`

```json
{ "status": "ok", "version": "0.6.0", "llm_provider": "fake", "fake_mode": true, "llm_available": true, "database": "sqlite" }
```

### `GET /maps`

```json
[
  { "id": "corridor", "name": "corridor",
    "description": "15x5 map split by a wall with one gap; the far checkpoint is battery-tight with a small battery.",
    "width": 15, "height": 5, "checkpoints": ["NEAR", "FAR"], "zones": ["R1"] },
  "…small_field, urban_block"
]
```

### `GET /maps/{map_id}`

```json
{
  "id": "small_field",
  "map": {
    "name": "small_field",
    "description": "8x8 open field: one building, one no-fly zone, two checkpoints. Used by the unit tests.",
    "width": 8, "height": 8, "base": [0, 0], "start": null,
    "obstacles":        [ { "id": "O1", "cells": null, "rect": [2, 2, 3, 3] } ],
    "restricted_zones": [ { "id": "R1", "cells": null, "rect": [5, 3, 6, 4] } ],
    "checkpoints":      [ { "id": "C1", "pos": [1, 6] }, { "id": "C2", "pos": [6, 6] } ]
  }
}
```

### `GET /scenarios`

These are the runtime event files you can pass to `execute`. Each event fires at a simulation tick.

```json
[
  { "id": "obstacle_on_route", "name": "obstacle_on_route",
    "description": "An obstacle appears at (3,6), on the leg C1 -> C2, while the drone is still flying to C1. …",
    "map_id": "small_field", "seed": 0,
    "events": [ { "tick": 4, "type": "obstacle_appears", "cell": [3, 6], "id": null } ] },
  "…5 more"
]
```

There are four event types:
- `obstacle_appears` with `cell`;
- `zone_closes` with `zone_id` and `cells`;
- `zone_opens` with `zone_id`;
- `battery_drain_change` with `multiplier`.

The six scenarios are `obstacle_on_route`, `zone_closes_on_route`, `zone_closes_over_checkpoint`, `battery_drain_increase`, `event_far_from_route` and `repair_impossible`. All of them are for `small_field`.

### `POST /missions` → 201

Request (`drone` is optional):

```json
{ "map_id": "small_field", "instruction": "Inspect C1 then C2 and return to base." }
```

Response (`MissionResponse`, also returned by `GET /missions/{id}`, `PUT …/contracts` and `POST …/confirm`):

```json
{
  "id": "6d47fbd4cfac",
  "map_id": "small_field",
  "instruction": "Inspect C1 then C2 and return to base.",
  "status": "draft",
  "drone": { "battery_capacity": 100.0, "initial_battery": null, "move_cost": 1.0, "inspect_cost": 2.0 },
  "contracts": [],
  "contracts_confirmed": false,
  "contracts_hash": "4f53cda18c2baa0c0354bb5f9a3ecbe5ed12ab4d8e11ba873c2f11161202b945",
  "confirmed_contracts_hash": null,
  "plan_versions": 0,
  "current_plan_version": null,
  "created_at": "2026-12-09T16:57:22.314858Z",
  "updated_at": "2026-12-09T16:57:22.314863Z"
}
```

### `GET /missions`

Returns a list of `MissionResponse`, newest first.

### `GET /missions/{mission_id}`

Returns one `MissionResponse`.

### `POST /missions/{mission_id}/contracts/extract`

No body. The LLM proposes contracts. They **replace** the mission's contracts and are **unconfirmed**.

```json
{
  "mission": { "id": "6d47fbd4cfac", "status": "draft", "contracts_confirmed": false, "…": "…" },
  "proposal": {
    "instruction": "Inspect C1 then C2 and return to base.",
    "proposed": [
      { "name": "obstacle_avoidance", "description": null, "type": "obstacle_avoidance" },
      { "name": "no_fly_zone", "description": null, "type": "no_fly_zone", "zones": null },
      { "name": "battery_reserve(20%)", "description": null, "type": "battery_reserve", "min_percent": 20.0, "require_return": true },
      { "name": "coverage(C1,C2)", "description": null, "type": "waypoint_coverage", "checkpoints": ["C1", "C2"] },
      { "name": "sequence(C1<C2)", "description": null, "type": "sequencing", "order": ["C1", "C2"] },
      { "name": "return_to_base", "description": null, "type": "return_to_base" }
    ],
    "confirmed": false
  },
  "llm_attempts": [
    { "attempt": 1, "timestamp": "2026-12-09T16:57:22+00:00", "provider": "fake", "model": "fake-canned",
      "latency_s": 0.0, "ok": true, "error_kind": null, "error": null,
      "raw_text": "{\"contracts\": [{\"type\": \"obstacle_avoidance\"}, …]}" }
  ]
}
```

There are six contract types. `name` must be unique; leave it out and a default is generated.

| `type` | Parameters | Meaning |
|---|---|---|
| `no_fly_zone` | `zones`: ids, or `null` for all zones | Never enter these zones |
| `obstacle_avoidance` | none | Never hit an obstacle or leave the map |
| `battery_reserve` | `min_percent` (0–100), `require_return` | Never drop below the reserve, counting the energy needed to get home |
| `waypoint_coverage` | `checkpoints`: ids, or `null` for all | Inspect these checkpoints |
| `sequencing` | `order`: at least 2 ids | Inspect them in this order |
| `return_to_base` | none | End the mission at the base |

### `PUT /missions/{mission_id}/contracts`

The operator's edits. The body is the **full** new list. After this call the contracts are unconfirmed again.

```json
{ "contracts": [
  { "type": "obstacle_avoidance" },
  { "type": "no_fly_zone" },
  { "type": "battery_reserve", "name": "battery_reserve(25%)", "min_percent": 25, "require_return": true },
  { "type": "waypoint_coverage", "checkpoints": ["C1", "C2"] },
  { "type": "sequencing", "order": ["C1", "C2"] },
  { "type": "return_to_base" }
] }
```

It responds with a `MissionResponse` where `"contracts_confirmed": false`.

### `POST /missions/{mission_id}/contracts/confirm`

No body. It confirms the mission's current contracts.

```json
{ "id": "6d47fbd4cfac", "status": "contracts_confirmed", "contracts_confirmed": true,
  "contracts_hash": "074e4e8c…d24a", "confirmed_contracts_hash": "074e4e8c…d24a", "…": "…" }
```

### `POST /missions/{mission_id}/plan`

No body. The LLM writes a new plan version, and only its format is checked here.

```json
{
  "mission_id": "6d47fbd4cfac",
  "plan": {
    "version": 1, "source": "llm", "parent_version": null,
    "actions": [
      { "type": "inspect", "waypoint": [1, 6], "target": "C1" },
      { "type": "inspect", "waypoint": [6, 6], "target": "C2" },
      { "type": "return_to_base", "waypoint": [0, 0], "target": null }
    ],
    "created_at": "2026-12-09T16:57:22.366508Z"
  },
  "llm_attempts": [ { "attempt": 1, "ok": true, "…": "…" } ]
}
```

There are three action types:
- `move`;
- `inspect`, which needs a `target` checkpoint id and must be on that checkpoint's cell;
- `return_to_base`.

### `POST /missions/{mission_id}/verify`

The body is optional: `{"plan_version": 2}`. Without it, the current version is verified.

```json
{
  "mission_id": "6d47fbd4cfac", "plan_version": 1, "passed": false,
  "safe_steps": [0, 1], "unsafe_steps": [2],
  "checks": [
    { "name": "obstacle_avoidance", "type": "obstacle_avoidance", "formula": "G(in_bounds & !in_obstacle)", "passed": false, "violation_count": 3 },
    { "name": "no_fly_zone", "type": "no_fly_zone", "formula": "G(!in_restricted)", "passed": false, "violation_count": 1 },
    "…"
  ],
  "violations": [
    { "contract_name": "no_fly_zone", "contract_type": "no_fly_zone", "issue": null, "formula": "G(!in_restricted)",
      "step_index": 2, "trace_index": 18,
      "state": { "index": 18, "step": 2, "position": [4, 4], "touched": [[5, 4]], "battery": 80.0,
                 "inspected": ["C1", "C2"], "status": "moving", "inspecting": null },
      "reason": "step 2 (return to base at (0,0)) clips the corner of restricted zone R1 at (5,4)",
      "blamed_action": { "type": "return_to_base", "waypoint": [0, 0], "target": null },
      "trace_prefix": ["…states 0..18…"] },
    "…"
  ],
  "steps": [
    "…",
    { "index": 2, "action": { "type": "return_to_base", "waypoint": [0, 0], "target": null },
      "safe": false, "violated_by": ["obstacle_avoidance", "no_fly_zone", "battery_reserve(25%)"] }
  ],
  "trace": [
    { "index": 0, "step": null, "position": [0, 0], "touched": [], "battery": 100.0, "inspected": [], "status": "start", "inspecting": null },
    "…one state per tick…"
  ]
}
```

Things to draw:
- **`trace`** is the whole flight path.
- **`unsafe_steps`** are the steps to highlight.
- **`violations[].reason`** is the text to show the operator.
- **`state.position` and `touched`** are where the problem is. `touched` is a cell the straight line clips at a corner.

### `POST /missions/{mission_id}/repair`

The body is optional: `{"plan_version": n}`. Repair changes only the failing part of the plan.
- If the repair is **accepted** and changed the plan, the result is stored as a new version (`source: "repair"`).
- If it is **rejected**, nothing is stored, and `attempts` explains why.

```json
{
  "mission_id": "6d47fbd4cfac", "status": "accepted",
  "message": "repaired in 1 attempt(s); the full verifier passes",
  "original_version": 1, "final_version": 2,
  "final_plan": [
    { "type": "inspect", "waypoint": [1, 6], "target": "C1" },
    { "type": "inspect", "waypoint": [6, 6], "target": "C2" },
    { "type": "move", "waypoint": [0, 3], "target": null },
    { "type": "return_to_base", "waypoint": [0, 0], "target": null }
  ],
  "attempts": [
    { "number": 1, "violation_key": "no_fly_zone", "contract_name": "no_fly_zone",
      "violation_reason": "step 2 (return to base at (0,0)) clips the corner of restricted zone R1 at (5,4)",
      "step_index": 2, "method": "search", "widened_by": 0, "window": "step 2", "outcome": "fixed",
      "detail": "replaced step 2 with 2 step(s); 'no_fly_zone' went from 1 to 0",
      "latency_s": 0.0015, "llm_calls": 0, "severity_before": 1, "severity_after": 0 }
  ],
  "metrics": {
    "approach": "aegis", "methods_used": ["search"], "attempts": 1, "llm_calls": 0, "latency_s": 0.0032,
    "original_steps": 3, "final_steps": 4, "steps_added": 1, "steps_removed": 0, "steps_changed": 1,
    "locked_original": 2, "locked_kept": 2, "preservation_lcs": 1.0, "preservation_locked": 0.6667
  },
  "final_verification": { "passed": true, "…": "same shape as /verify" }
}
```

`method` is `search` (A* path search) or `llm`. `preservation_lcs` is the share of the original steps kept unchanged.

### `GET /missions/{mission_id}/plans`

```json
{
  "mission_id": "6d47fbd4cfac", "current_version": 2,
  "plans": [
    { "version": 1, "source": "llm",    "parent_version": null, "actions": ["…"], "created_at": "…" },
    { "version": 2, "source": "repair", "parent_version": 1,    "actions": ["…"], "created_at": "…" }
  ]
}
```

### `POST /missions/{mission_id}/execute` → 202

This starts a simulated flight of the current plan with the runtime monitor, and returns immediately. Every field of the body is optional.

```json
{ "scenario_id": "obstacle_on_route", "seed": 0, "tick_delay_ms": 20 }
```

- `scenario_id`: events to inject. Leave it out for a flight with no events.
- `tick_delay_ms`: the pause between ticks, from 0 to 5000. The default is 200, which is good for animation. Use 0 in tests.

```json
{
  "run_id": "15874b29d0db", "mission_id": "6d47fbd4cfac", "status": "running",
  "scenario_id": "obstacle_on_route", "seed": 0, "tick_delay_ms": 20,
  "websocket_url": "/ws/runs/15874b29d0db"
}
```

### `GET /runs/{run_id}`

`status` is one of these:
- `running`: no `result` yet.
- `finished`: `result` is filled in.
- `failed`: see `error`.

```json
{
  "run_id": "15874b29d0db", "mission_id": "6d47fbd4cfac", "scenario_id": "obstacle_on_route",
  "seed": 0, "tick_delay_ms": 20, "status": "finished",
  "created_at": "…", "finished_at": "…", "error": null,
  "result": {
    "metrics": {
      "approach": "aegis", "scenario": "obstacle_on_route", "seed": 0, "ticks": 28,
      "violation_detected": true, "detections": 1, "detection_lead_ticks": 6, "detection_lead_steps": 2,
      "repairs_triggered": 1, "repair_success": true, "repair_methods": ["search"],
      "repair_attempts": 1, "repair_llm_calls": 0, "repair_latency_s": 0.002,
      "outcome": "completed", "operator_needed": false,
      "checkpoints_planned": ["C1", "C2"], "checkpoints_done": ["C1", "C2"], "checkpoints_skipped": [],
      "actual_violations": 0, "actual_violation_kinds": [],
      "battery_start": 100.0, "battery_final": 70.0, "battery_min": 70.0, "battery_reserve": 25.0,
      "planned_battery_used": 28.0, "battery_used": 30.0, "extra_battery_used": 2.0,
      "contract_adaptations": 0, "operator_review_needed": false, "message": "mission completed"
    },
    "detections": ["…same objects as the WS detection messages…"],
    "repairs": ["…same as WS repair_result…"],
    "events": [ { "tick": 4, "type": "obstacle_appears", "description": "obstacle X4_3_6 appears at (3,6)",
                  "fired": true, "remaining_plan_affected": true, "repair_triggered": true } ],
    "actual_violations": [],
    "contract_adaptations": [],
    "operator_review_needed": false,
    "executed": ["…the plan as actually flown…"],
    "original_plan": ["…"],
    "path": [[0, 0], [0, 1], [0, 2], [0, 3], [1, 3], "…", [0, 0]]
  }
}
```

`outcome` is one of:
- `completed`;
- `partial` (some checkpoints were skipped; `checkpoints_skipped` gives the reasons);
- `returned_to_base` (repair was impossible, so the drone flew home safely);
- `holding` (no safe option; `operator_needed: true`).

**`operator_review_needed: true`** means the monitor adapted contracts during the flight, for example because a zone closed or a checkpoint was dropped. `contract_adaptations` lists each change with the original and the adapted contract. Show it to the operator. The mission's confirmed contracts are never changed.

### `GET /missions/{mission_id}/runs`

Returns every run of the mission as a list of `RunResponse`.

---

## 6. WebSocket: `WS /ws/runs/{run_id}`

Connect any time after `execute`.
- You get **every** message from the start (`seq` 0, 1, 2, …). Earlier messages are replayed, so nothing is missed.
- The server closes the socket after the last message. **The last message is always `outcome`.**
- A finished run can be replayed the same way, even after the server restarts.
- For an unknown run you get one error object (`{"error": "run_not_found", …}`), then the socket closes with code `4404`.

```js
const ws = new WebSocket(`ws://127.0.0.1:8000/ws/runs/${runId}`);
ws.onmessage = (e) => {
  const msg = JSON.parse(e.data);
  switch (msg.type) {
    case "state":   moveDrone(msg.position, msg.battery); break;
    case "outcome": showOutcome(msg.outcome, msg.metrics); break;
    // event, detection, repair_started, repair_result, contract_adapted, checkpoint_skipped
  }
};
```

Every message has `type`, `run_id`, `seq` and `tick`. These are the message types, as real examples.

**`state`**: once per tick. Tick 0 is before take-off.

```json
{ "run_id": "15874b29d0db", "seq": 9, "tick": 5, "type": "state", "step": 0,
  "action": { "type": "inspect", "waypoint": [1, 6], "target": "C1" },
  "position": [1, 4], "touched": [], "battery": 95.0, "status": "moving", "inspected": [] }
```

`status` is one of `start`, `moving`, `arrived` or `inspecting`.

**`event`**: something changed in the world.

```json
{ "run_id": "15874b29d0db", "seq": 5, "tick": 4, "type": "event",
  "event": { "tick": 4, "type": "obstacle_appears", "cell": [3, 6], "id": null },
  "description": "obstacle X4_3_6 appears at (3,6)" }
```

**`detection`**: the monitor found a problem *ahead* of the drone.

```json
{ "run_id": "15874b29d0db", "seq": 6, "tick": 4, "type": "detection",
  "detection": { "tick": 4, "trigger": "event", "trigger_detail": "obstacle X4_3_6 appears at (3,6)",
    "contract_name": "obstacle_avoidance", "contract_type": "obstacle_avoidance",
    "reason": "step 1 (inspect C2 at (6,6)) flies into obstacle X4_3_6 at (3,6)",
    "position": [1, 3], "current_step": 0, "violating_step": 1,
    "detection_lead_ticks": 6, "detection_lead_steps": 2 } }
```

`detection_lead_ticks` is how many ticks before the drone would have reached the problem.

**`repair_started`**: the drone pauses while repair runs.

```json
{ "run_id": "15874b29d0db", "seq": 7, "tick": 4, "type": "repair_started",
  "reason": "step 1 (inspect C2 at (6,6)) flies into obstacle X4_3_6 at (3,6)",
  "remaining_plan": [ { "type": "inspect", "waypoint": [1, 6], "target": "C1" }, "…" ] }
```

**`repair_result`**

```json
{ "run_id": "15874b29d0db", "seq": 8, "tick": 4, "type": "repair_result",
  "repair": { "tick": 4, "decision": "resume", "status": "accepted", "methods": ["search"],
    "attempts": 1, "llm_calls": 0, "latency_s": 0.002,
    "message": "remaining plan repaired (step numbers count from the current position): repaired in 1 attempt(s); the full verifier passes",
    "skipped": [],
    "remaining_before": ["…"],
    "remaining_after": [
      { "type": "inspect", "waypoint": [1, 6], "target": "C1" },
      { "type": "move", "waypoint": [3, 7], "target": null },
      { "type": "inspect", "waypoint": [6, 6], "target": "C2" },
      "…"
    ],
    "preservation_lcs": 1.0 } }
```

- `decision` is `resume`, `return_to_base` or `hold`.
- `status` is `accepted`, `rejected` or `not_run`. It is `not_run` when skipping a checkpoint alone made the plan safe.
- Draw `remaining_after` as the new route.

**`contract_adapted`**: a contract was adapted mid-flight. This makes `operator_review_needed` true.

```json
{ "run_id": "c8650a44c246", "seq": 6, "tick": 4, "type": "contract_adapted",
  "adaptation": { "tick": 4, "contract_name": "no_fly_zone", "change": "modified",
    "what": "zones: ['R1'] -> ['R1', 'Z2']",
    "why": "restricted zone Z2 closes over (5,6), (6,6), (5,7), (6,7)",
    "original": { "name": "no_fly_zone", "description": null, "type": "no_fly_zone", "zones": null },
    "adapted":  { "name": "no_fly_zone", "description": null, "type": "no_fly_zone", "zones": ["R1", "Z2"] } } }
```

`change` is `added`, `modified` or `dropped`. For `dropped`, `adapted` is `null`.

**`checkpoint_skipped`**

```json
{ "run_id": "c8650a44c246", "seq": 9, "tick": 4, "type": "checkpoint_skipped",
  "checkpoint": { "id": "C2", "reason": "checkpoint C2: (6,6) is inside restricted zone Z2", "tick": 4 } }
```

**`outcome`**: always last.

```json
{ "run_id": "15874b29d0db", "seq": 33, "tick": 28, "type": "outcome",
  "outcome": "completed", "message": "mission completed", "operator_review_needed": false,
  "metrics": { "outcome": "completed", "violation_detected": true, "detection_lead_ticks": 6, "…": "same as GET /runs result.metrics" } }
```

If the run crashed inside the server, `outcome` is `"error"` and `metrics` is `null`.

These are real sequences, ignoring `state` messages:
- `obstacle_on_route`: `event`, `detection`, `repair_started`, `repair_result`, then states until `outcome: completed`.
- `zone_closes_over_checkpoint`: `event`, `contract_adapted`, `detection`, `repair_started`, `checkpoint_skipped`, `contract_adapted`, `contract_adapted`, `repair_result`, then `outcome: partial` with `operator_review_needed: true`.

---

## 7. Quick test from a terminal

```bash
curl -s localhost:8000/health
curl -s -X POST localhost:8000/missions -H "Content-Type: application/json" \
     -d '{"map_id":"small_field","instruction":"Inspect C1 then C2 and return to base."}'
# then, with the returned id:
curl -s -X POST localhost:8000/missions/<id>/contracts/extract
curl -s -X POST localhost:8000/missions/<id>/contracts/confirm
curl -s -X POST localhost:8000/missions/<id>/plan
curl -s -X POST localhost:8000/missions/<id>/verify
curl -s -X POST localhost:8000/missions/<id>/repair
curl -s -X POST localhost:8000/missions/<id>/execute -H "Content-Type: application/json" \
     -d '{"scenario_id":"obstacle_on_route","tick_delay_ms":100}'
curl -s localhost:8000/runs/<run_id>
```

On Windows PowerShell, use `curl.exe` and put the JSON in single quotes. Or just use http://127.0.0.1:8000/docs.

If a schema changes, regenerate the spec with `python -m api.main --export-openapi`. A test fails if `docs/openapi.json` is out of date.
