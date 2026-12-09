# Architecture

AEGIS checks LLM-written drone mission plans before and during flight.

**Core rule: the LLM proposes, deterministic code decides.** A language model may:
- propose contracts;
- propose a plan;
- propose replacement steps.

Nothing it writes is trusted. Every plan that is flown has passed the deterministic LTLf verifier.
The diagram is in `../../docs/images/aegis_architecture.png`.

```
instruction + map
      │
      ▼
 contracts/extractor ──► proposed contracts ──► operator confirms (hash recorded)
      │                                               │
      ▼                                               ▼
 planner/llm_planner ──► plan ──► verifier ──pass──► ready ──► runtime monitor + simulator
                                    │  ▲                         │         ▲
                                 fail  │ re-verify               │ event   │ repaired plan
                                    ▼  │                         ▼         │
                              repair loop (search or LLM, ◄──── re-check fails
                              dependency window, splice)
```

## Packages (`aegis/`)

| Package | Responsibility |
|---|---|
| `core/` | Data models: `Grid` (map, obstacles, zones, checkpoints), `Plan`/`Action`, `State`, `DroneConfig`, `Mission` (versioned plans, confirmed-contract hash), `ExecutionTrace`, errors. |
| `contracts/` | The contract DSL (`templates.py`, documented in `contract_dsl.md`). `compiler.py` compiles each contract to an LTLf formula over a map. `extractor.py` turns an instruction into a proposal through the LLM; the proposal stays unconfirmed until the operator confirms it. |
| `llm/` | The only way to reach a model. `client.py` holds `LLMProvider`, configuration and the registry. Providers: `ollama.py`, `fake.py` (scripted or canned replies for tests and fake mode), `canned.py`. `structured.py` parses and validates JSON, with retries. |
| `planner/` | Instruction + map + confirmed contracts → plan. Only the format is checked here. |
| `verifier/` | `trace_builder.py` replays a plan cell by cell. Its `remaining_path` is shared with the simulator. `propositions.py` labels states; `ltlf.py` evaluates formulas; `verifier.py` produces pass/fail, counterexamples and per-step blame. `cross_check.py` is an independent checker, written from the contract definitions, used only to test the verifier. |
| `repair/` | `loop.py` repairs one violation per round and re-verifies the whole plan each time. `router.py` sends geometric violations to search and coverage/order violations to the LLM. `dependency.py` sets the repair window; `astar.py` is the search; `llm_repairer.py` asks the LLM for replacement steps; `splice.py` inserts the result under locks and measures preservation. `regenerate_full_plan` is the evaluation baseline. |
| `simulation/` | `GridSimulator`: one tick per cell, inspection or arrival. Battery drain multiplier and optional noise. Seeded. |
| `runtime/` | `events.py` holds scenarios and events (obstacle appears, zone closes or opens, battery drain changes). `monitor.py` re-verifies the remaining plan at every step and every event, records detections and contract adaptations, and runs the `aegis`, `no_monitor` and `preflight_only` approaches. `resume.py` decides what to do after a detection: skip unreachable checkpoints, repair, return to base, or hold. |
| `pipeline/` | `config.py` loads settings (`configs/*.yaml`, environment, `.env`). `orchestrator.py` runs the stages extract → confirm → plan → verify → repair → ready → execute → results. |

## API (`api/`)

FastAPI app (`main.py`):
- one REST endpoint per stage (`routes/`);
- a WebSocket stream of a run (`websocket.py`);
- a SQLite store through SQLAlchemy (`db/`);
- uniform errors (`errors.py`).

Reference: `api.md` and `openapi.json`.

## Evaluation (`evaluation/`, `scripts/`)

- `scripts/generate_missions.py` writes the seeded mission sets (`missions/<tier>/`).
- `evaluation/experiments/` holds the experiment CLIs; `evaluation/metrics/` the metrics, with 95% confidence intervals.
- `evaluation/make_plots.py` draws the figures.

See `experiments.md`.

## Invariants (all tested)

- **Unconfirmed contracts block planning.** Planning, repair and execution all refuse unconfirmed contracts. The confirmed contracts are never modified at runtime; adaptations are copies, and they are recorded.
- **Only the verifier accepts a plan.** Repair can only propose; the full verifier must pass.
- **The monitor checks exactly the cells the simulator will fly.** Mid-leg, it checks the rest of the original leg (`trace_builder.remaining_path`, used by both).
- **Same seed, same run.** No randomness without a seed.
- **Tests use FakeLLM only.** No network, no API keys.
