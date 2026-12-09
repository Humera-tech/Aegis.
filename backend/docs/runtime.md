# Runtime: simulation, events, monitor, resume

Module 5. The code is in `aegis/simulation/` and `aegis/runtime/`, the scenarios are in `missions/runtime_events/`, and the tests are `tests/unit/test_simulation.py` and `tests/unit/test_runtime.py`.

## Ticks

- One tick is one cell flown, one inspection, or one zero-length arrival. These are exactly the states the verifier's trace builder produces.
- The run's state number `t` is the state after `t` ticks. State 0 is on the ground.
- The simulator flies with the verifier's own `line_sweep`, which is imported, not copied. With no events, the simulated states are identical to `build_trace(plan)`; a test checks this.
- `drain_multiplier` scales every battery cost.
- Optional `battery_noise` multiplies each tick's drain by a factor drawn uniformly from `[1 - noise, 1 + noise]`, using a `random.Random(seed)`. The same seed always gives the same run.

## Scenario files

Scenario files live in `missions/runtime_events/*.json`. Unknown keys are rejected everywhere, as in the map files.

```json
{
  "name": "obstacle_on_route",
  "description": "...",
  "map": "small_field",
  "drone": {"battery_capacity": 100},
  "contracts": [{"type": "no_fly_zone"}, {"type": "battery_reserve", "min_percent": 20}],
  "plan": [{"type": "inspect", "waypoint": [1, 6], "target": "C1"}],
  "seed": 0,
  "battery_noise": 0.0,
  "events": [{"type": "obstacle_appears", "tick": 4, "cell": [3, 6]}]
}
```

`drone`, `seed`, `battery_noise` and `events` are optional. The contracts are the mission's confirmed contracts.

| Event | Fields | Effect |
|---|---|---|
| `obstacle_appears` | `tick`, `cell`, optional `id` | Adds a one-cell obstacle. It cannot cover the base or a checkpoint (the map rules); use a zone for that. |
| `zone_closes` | `tick`, `zone_id` (new), `cells` | Adds a restricted zone. A zone closed mid-mission is always forbidden. |
| `zone_opens` | `tick`, `zone_id` (existing) | Removes a restricted zone. |
| `battery_drain_change` | `tick`, `multiplier` | Sets the drain multiplier; 1.0 means as planned. |

- An event with `tick: T` fires once `T` ticks have run, before the drone's next move. `T` must be at least 1.
- Every event is checked against the map as it will be at that moment, when the scenario is loaded.

## Monitor (approach `aegis`)

The monitor keeps its own world model, built from the events it observes. It re-verifies the remaining plan from the drone's current state with `Verifier.verify(remaining, initial=state, first_step=k)`. It does this at three moments:
- before take-off;
- after every completed step;
- immediately when an event fires.

What happens next depends on the result:
- **The check passes.** Nothing changes, so an event that doesn't touch the remaining plan never triggers a repair. The current leg is re-committed from the current cell, so the drone flies exactly what was just verified.
- **The check fails.** It is recorded as a detection:
  - `detection_lead_ticks`: the number of ticks until the drone would reach the violating state. 1 or more means it was caught before getting there.
  - `detection_lead_steps`: the violating step minus the last completed step. 1 means the violation is in the step in progress or the next step.

## Resume (`runtime/resume.py`)

When a check fails, the drone pauses and the following runs in order:

1. **Skip.** A remaining checkpoint whose cell is now blocked, or that no safe route can reach, is skipped and reported with its reason. Its inspection is dropped, and the coverage and ordering contracts stop requiring it. The mission then ends as `partial`.
2. **Repair.** `RepairLoop.run(remaining, initial=state)` runs. Executed steps are not part of that plan, so they can't be changed, and the current position is the start point.
3. **Accepted.** The drone resumes.
4. **Rejected.** The drone returns to base by A* if a route exists that keeps the battery reserve; that route is verified against the safety contracts. If there is no such route, the drone holds position and the run reports "operator needed". It never flies a plan the verifier rejects.

## Baselines

All three approaches use the same simulator, the same events and the same ground-truth recorder. The recorder checks each tick against the true world.

- **`no_monitor`** flies the original plan blindly.
- **`preflight_only`** verifies once before take-off and never again (the As You Wish approach). If that check fails, the drone does not take off: outcome `not_started`.

A collision, leaving the map, or an empty battery ends the flight (`crashed`). Zone entries and reserve breaches are recorded, and the flight goes on.

## Metrics (`RuntimeMetrics`)

- **Detection:** `violation_detected`, `detection_lead_ticks`, `detection_lead_steps`.
- **Repair:** `repairs_triggered`, `repair_success`, `repair_methods` (`search`, `llm` or `fallback_astar`), `repair_attempts`, `repair_llm_calls`, `repair_latency_s`.
- **Outcome:** `outcome` (`completed`, `partial`, `returned_to_base`, `holding`, `crashed` or `not_started`) and `operator_needed`.
- **Checkpoints:** `checkpoints_planned`, `checkpoints_done`, and `checkpoints_skipped` (each with its reason).
- **Violations:** `actual_violations` and `actual_violation_kinds`.
- **Battery:** `battery_min`, `battery_reserve`, `planned_battery_used`, `battery_used` and `extra_battery_used`.
  - `planned_battery_used` is the original plan's use in the original world.
  - `extra_battery_used` is `battery_used - planned_battery_used`.

`RuntimeRun.deterministic_view()` drops wall-clock latencies, so you can compare two runs with the same seed.

```python
from aegis.runtime.events import load_scenario
from aegis.runtime.monitor import run_aegis, run_no_monitor, run_preflight_only
run = run_aegis(load_scenario("obstacle_on_route"))
print(run.metrics.model_dump_json(indent=2))
```
