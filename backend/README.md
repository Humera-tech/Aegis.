# AEGIS backend

Contract-based verification and repair of LLM-generated drone mission plans, before and during
flight. **The LLM proposes, deterministic code decides.**

Requires Python 3.13.

## Setup

```bash
python -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt   # exact versions: requirements-lock.txt
cp .env.example .env              # Windows: copy .env.example .env
```

To run without any model, set `LLM_PROVIDER=fake` in `.env`. Fake mode uses built-in canned
replies, so no Ollama, no API key and no network are needed.

For a real model, install Ollama and pull the model named in `configs/llm.yaml`:

```
ollama pull llama3.1:8b
```

## Run

```bash
python scripts/smoke_test.py                      # one fake-mode mission through every stage: PASS/FAIL
uvicorn api.main:app --reload --port 8000         # API; docs at http://127.0.0.1:8000/docs
pytest                                            # all tests (fake LLM only, no network)
python scripts/validate_contract_dsl.py           # check every contract file in missions/
python scripts/generate_missions.py --seed 0      # regenerate the evaluation mission sets
```

## Layout

| Path | Contents |
|---|---|
| `aegis/` | The engine: contracts, LLM layer, planner, verifier, repair, simulation, runtime monitor, pipeline. |
| `api/` | FastAPI app: REST stages, WebSocket run stream, SQLite store. |
| `configs/` | `llm.yaml`, `verifier.yaml` (including repair), `simulator.yaml`; `experiments/ablation_v1.yaml` records the evaluation settings. |
| `missions/` | `maps/`, the generated `easy/ medium/ hard/ adversarial/` sets, `runtime_events/` and `real_incidents/` scenarios. |
| `evaluation/` | Experiment CLIs, metrics, `make_plots.py`, and `results/`. |
| `scripts/` | Mission generator, smoke test, contract validator. |
| `tests/` | Unit and integration tests. |
| `docs/` | Documentation, listed below. |

## Documentation

| File | Topic |
|---|---|
| `docs/architecture.md` | Components and invariants |
| `docs/contract_dsl.md` | The contract language |
| `docs/api.md` | The REST and WebSocket API (`docs/openapi.json`) |
| `docs/runtime.md` | Simulation, events, the monitor, review flags |
| `docs/experiments.md` | What is measured, exact commands, fairness rules |
| `docs/demo.md` | A five-minute walkthrough |
| `docs/research_gap.md` | Where AEGIS sits |
