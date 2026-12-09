# Demo

A five-minute walkthrough in **fake mode**: built-in canned LLM replies, so no Ollama, no API key
and no network are needed. Run every command from `backend/` with the virtual environment active.

## 1. One command: the whole pipeline

```
python scripts/smoke_test.py
```

This takes one mission on `small_field` ("Inspect C1, then C2, and return to base...") through
every stage and prints PASS or FAIL for each:

| Stage | What happens |
|---|---|
| extract | 6 contracts proposed |
| confirmation required | planning is refused until the contracts are confirmed |
| confirm | the contracts are confirmed |
| plan | the canned planner's straight-line plan clips the corner of zone R1 |
| verify | the verifier reports it with a counterexample |
| repair | a targeted repair fixes it and keeps every original step |
| ready | the repaired plan passes every contract |
| execute (with event) | the flight runs with an obstacle appearing on the route mid-flight; AEGIS detects it before the drone gets there, repairs the remaining plan and completes both checkpoints |
| results | the run's results are checked, and the independent checker agrees with the verifier on the flown plan |

Nothing is written to `data/`.

## 2. The API, step by step

Set `LLM_PROVIDER=fake` in `.env`, then start the server:

```
uvicorn api.main:app --reload --port 8000
```

Interactive docs are at http://127.0.0.1:8000/docs. With curl:

```
curl -s -X POST localhost:8000/missions -H "Content-Type: application/json" \
     -d '{"map_id": "small_field", "instruction": "Inspect C1, then C2, and return to base. Keep 20% battery."}'
#  -> {"id": "<MID>", ...}
curl -s -X POST localhost:8000/missions/<MID>/contracts/extract   # proposed, NOT confirmed
curl -s -X POST localhost:8000/missions/<MID>/plan                # 409: confirm the contracts first
curl -s -X POST localhost:8000/missions/<MID>/contracts/confirm   # the operator confirms
curl -s -X POST localhost:8000/missions/<MID>/plan                # plan v1
curl -s -X POST localhost:8000/missions/<MID>/verify              # violations + counterexamples
curl -s -X POST localhost:8000/missions/<MID>/repair              # plan v2, verified
curl -s -X POST localhost:8000/missions/<MID>/execute -H "Content-Type: application/json" \
     -d '{"scenario_id": "obstacle_on_route", "tick_delay_ms": 200}'   # -> run_id (202)
curl -s localhost:8000/runs/<RUN_ID>                              # metrics, detections, repairs
```

Watch a run live over the WebSocket at `ws://127.0.0.1:8000/ws/runs/<RUN_ID>`. It streams every
state, event, detection, repair, contract adaptation and the final outcome. `GET /scenarios` lists
the event files.

## 3. AEGIS vs the baselines on one scenario

```python
from aegis.runtime.events import load_scenario
from aegis.runtime.monitor import run_aegis, run_no_monitor, run_preflight_only

s = load_scenario("collision_new_obstacle")   # also try: zone_closes_over_checkpoint, battery_depletion_before_return
for run in (run_aegis(s), run_no_monitor(s), run_preflight_only(s)):
    m = run.metrics
    print(m.approach, m.outcome.value, m.actual_violation_kinds, m.detection_lead_ticks)
```

AEGIS completes the scenario. The other two approaches crash into the new obstacle.

The `real_incidents/` scenarios are **modelled on common incident types**. They do not reproduce
any specific real incident.

## 4. The evaluation

See `experiments.md`. These three experiments run in about a minute with no LLM:

```
python evaluation/experiments/run_verification_accuracy.py --plans 5000
python evaluation/experiments/run_runtime.py --events-per-mission 5
python evaluation/make_plots.py
```
