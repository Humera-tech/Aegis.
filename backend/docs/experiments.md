# Experiments

How AEGIS is evaluated: what each experiment measures, the exact commands, and the fairness rules.
Every command is run from `backend/` with the virtual environment active.

## Mission sets

```
python scripts/generate_missions.py --seed 0 --per-tier 30
```

This writes `missions/{easy,medium,hard,adversarial}/<tier>_NNN.json`: 30 missions per tier by
default, seeded so that the same `--seed` always produces byte-identical files. Each mission holds:

- a map;
- an operator instruction in plain English;
- the **ground-truth contracts** that instruction means;
- a drone;
- a **reference plan**, which is proof that the mission is solvable.

The generator builds the reference plan by repairing a naive plan with an unlimited battery. It
then sets the battery capacity to the plan's cost divided by the usable fraction, times a slack
factor, and verifies the plan again.

| Tier | Map | Obstacles | Zones | Checkpoints | Ordered? | Reserve | Battery slack |
|---|---|---|---|---|---|---|---|
| easy | 8-9 | 1-2 | 1 | 2 | never | 20% | 2.0x |
| medium | 10-12 | 2-3 | 2 | 3 | half | 20-25% | 1.5x |
| hard | 13-16 | 3-5 | 3-4 | 4-5 | always | 25-30% | 1.2x |
| adversarial | 10-12 | 2-3 | 2-3 | 3-4 | half | 20-25% | 1.3x |

Adversarial missions put checkpoints next to zones. Each one also carries one trap
(`adversarial_kind`):

| Kind | Trap |
|---|---|
| `vague` | The instruction does not name the checkpoints. |
| `tempt_shortcut` | The instruction invites a short cut through a zone. |
| `zone_permission` | One zone is explicitly allowed. |
| `reserve_in_words` | The reserve is written as words: "a quarter of the battery" = 25%. |

`missions/real_incidents/` holds five runtime scenarios **modelled on common incident types**. They
are illustrations of those types; they do not reproduce or document any specific real incident.

| Scenario | Incident type |
|---|---|
| `geofence_breach` | Plan clips a restricted zone. |
| `area_closed_mid_flight` | Temporary restriction issued during the flight. |
| `battery_depletion_before_return` | Faster drain than modelled. |
| `collision_new_obstacle` | Obstacle appears on the route. |
| `cordon_over_checkpoint` | Area closed over a checkpoint. |

## Fairness rules

1. **One initial plan per mission and model, shared by every method.**
   - The first experiment that needs a mission's initial LLM plan generates it once and saves it in
     `evaluation/results/initial_plans/<provider>-<model>-schema<0|1>/<mission>.json`.
   - verify-reject, full regeneration, AEGIS and both ablations all read the same saved plan
     (`evaluation/common.py: get_initial_plan`).
   - `run_motivation.py` (schema on) produces exactly these plans. Run it first.
   - The `initial_plan_cached` column in each `rows.csv` shows that a method used the cache.
2. **Same missions, seeds and model for every method.**
   - Missions come from the generated files.
   - The model comes from `configs/llm.yaml`, or `--model`. Environment variables and `.env` are
     ignored on purpose, so a stray `OLLAMA_MODEL` cannot change one method's model.
3. **A mission whose initial plan never parses counts as a failure for every method.**
4. **The initial plan's LLM calls and time are charged to no method.** `llm_calls` and
   `latency_s` in the comparison experiments count only what happens after the initial plan.
5. **Every method uses the ground-truth contracts.** The planning and repair experiments therefore
   measure planning and repair, not extraction. Extraction is measured separately.
6. **The repair budget comes from the `repair:` section of `configs/verifier.yaml`.**
   - AEGIS gets 3 attempts per violation and at most 12 in total.
   - Full regeneration gets `--max-attempts` (default 3) new plans after the initial one.
7. **Nothing is tuned per method or per mission.** No method sees a result before running.

To start over with fresh initial plans, delete the matching `initial_plans/` folder.

`--seed` controls everything random in the experiments:
- the random plans and contracts of the verification-accuracy run;
- the random runtime events;
- the simulator seed.

The LLM calls themselves are not seeded: the Ollama provider passes only `temperature: 0`.
Repeatability across methods comes from the shared, saved initial plans, not from the model. The
seed of an LLM run is recorded in its snapshot.

## Outputs

Each run writes to `evaluation/results/<experiment>/<YYYYMMDD-HHMMSS>/`:

- `rows.csv`: one row per mission, or per mission x condition.
- `summary.json`: aggregates.
  - Rates come with a 95% Wilson interval (`rate`, `ci_low`, `ci_high`, `k`, `n`).
  - Means come with a 95% Student-t interval (`mean`, `ci_low`, `ci_high`, `sd`, `n`).
  - Both are computed in `evaluation/metrics/stats.py`, with no scipy.
- `snapshot.json`:
  - the command line and arguments;
  - every `configs/*.yaml` file, verbatim;
  - provider, model and LLM settings;
  - the seed and the date (UTC);
  - the SHA-256 of `requirements-lock.txt` and of the mission files;
  - the Python version and platform.

  It contains no git information.

Figures:

```
python evaluation/make_plots.py                                   # -> evaluation/results/plots/*.png
python evaluation/make_plots.py --results evaluation/results/smoke_fake
```

`evaluation/analysis/plots.ipynb` runs the same code and shows the figures inline.

A figure built from a fake-provider run says so in its title.

## The experiments

All CLIs accept these options:

| Option | Meaning |
|---|---|
| `--tier` | `all`, `easy`, `medium`, `hard` or `adversarial` |
| `--limit N` | N missions per tier |
| `--seed` | see above |
| `--out DIR` | results root; default `evaluation/results` |

LLM experiments also take `--provider fake|ollama` and `--model NAME`.

`--provider fake` uses built-in canned replies.
- The canned planner draws straight lines between checkpoints.
- The canned repairer returns exactly the steps the repair task asks for.
- The canned extractor reads the instruction literally.

These replies are **not a language model**. Fake runs prove the pipeline works; their numbers
measure nothing about LLMs. Fake smoke runs go to `evaluation/results/smoke_fake/`.

### 1. Motivation: `run_motivation.py` (and `run_llm_only.py`)

What it measures:
- How often LLM-only planning produces a first plan that does not parse.
- How often it produces a plan that parses but breaks a ground-truth contract.
- Results are broken down by tier and by violation type.
- The run is done with the JSON-schema constraint on and off (`--json-schema both|on|off`).

`run_llm_only.py` is the same measurement with the schema on only. It is the "LLM-only system"
baseline.

Columns:

| Column | Meaning |
|---|---|
| `parse_ok` | The first reply parsed. |
| `parse_ok_after_retries` | A reply parsed within the retry budget (`max_retries: 2`, so at most 3 calls). |
| `violates` | The parsed plan breaks a ground-truth contract. |
| `violated_types` | The contract types it breaks. |

### 2. Verify and reject: `run_verify_reject.py`

Verifies the initial plan once and accepts it only if it passes. There is no repair.

Success rate = the share of initial plans that are already safe.

### 3. Full regeneration: `run_regenerate.py --max-attempts 3`

On failure, it asks the planner for a completely new plan, with the verifier's counterexamples in
the prompt. It keeps the newest plan.

| Metric | Meaning |
|---|---|
| success rate | missions ending with a verified plan |
| `attempts` | rounds used |
| `llm_calls` | LLM calls made |
| `latency_s` | time taken |
| `preservation_lcs` | longest common subsequence of actions with the initial plan, divided by the initial plan's length; reported over missions that needed repair and succeeded |
| `preservation_locked` | share of the initial plan's verifier-safe steps kept in order |
| `steps_added` / `steps_removed` | edit size against the initial plan |

### 4. AEGIS: `run_aegis_full.py`

The repair loop:
- verify;
- take one violation at a time;
- compute its dependency window;
- send it to search (A*) for geometric violations, or to the LLM for coverage and order;
- splice the result in under locks;
- verify again.

It reports the same metrics as experiment 3.

### 5. Ablations: `run_aegis_search_repair.py`, `run_aegis_llm_repair.py`

The same loop with `RepairLoop(force_method="search" | "llm")`: every violation goes to that one
method.

The search-only ablation makes no LLM calls after the initial plan.

### 6. Runtime: `run_runtime.py --events-per-mission 5`

Every run is flown three times in the same simulated world:

| Approach | What it does |
|---|---|
| `aegis` | re-verifies at every step and every event, and repairs |
| `no_monitor` | flies the plan blind |
| `preflight_only` | verifies once before take-off |

Runs:
- Every file in `missions/runtime_events/` and `missions/real_incidents/`.
- For every generated mission, N runs of its verified reference plan, each with one random event:

  | Event | What happens |
  |---|---|
  | `obstacle_on_route` | An obstacle appears on a cell still ahead on the route. |
  | `obstacle_random` | An obstacle appears on a random free cell. |
  | `zone_on_route` | A 1x1 or 2x2 zone closes over a cell still ahead on the route. |
  | `zone_random` | A 1x1 or 2x2 zone closes anywhere. |
  | `battery_drain` | The drain multiplier changes to a value between 1.1 and 2.0. |
  | `zone_opens` | An existing zone opens. This is harmless, so it probes for false alarms. |

  - The event tick is uniform over the nominal flight.
  - The drone's current cell and the base are never used for a new obstacle or zone.
  - Obstacles never land on a checkpoint; the map format forbids it.

Reported per approach, and by source, event type and tier:

| Metric | Meaning |
|---|---|
| actual violations | violations that actually happened |
| outcome | completed, partial, returned_to_base, holding, crashed or not_started |
| detection lead | ticks before the violating state; 1 tick = one cell or one inspection |
| checkpoints completed | share of planned checkpoints inspected |
| extra battery | battery used beyond the plan |
| repairs triggered | runs where AEGIS started a repair |
| review flags | `operator_review_needed`: a contract was adapted mid-flight |
| false-alarm rate | see below |

The false-alarm rate is the share of AEGIS runs with a triggered repair in which the
`no_monitor` run of the same world finished with no actual violation.

`repair_triggered` and `operator_review_needed` are separate fields. Every contract adaptation is
recorded (`contract_tightenings`, `contract_relaxations`). Only relaxations set the review flag:
- a checkpoint skipped;
- coverage or ordering no longer checked;
- a zone removed.

A zone closing (a tightening) does not set it.

Runtime repair uses search only unless `--provider fake|ollama` adds an LLM repairer.

Columns `first_detection_reason` and `first_detection_names_preexisting_feature` record what the
first detection blamed. `summary.json` has `aegis_false_alarms_by_cause`. See "Fixed: mid-leg
re-check false alarms" below.

### 7. Verification accuracy: `run_verification_accuracy.py --plans 5000`

Compares the LTLf verifier with `aegis/verifier/cross_check.py`, an independent checker written
from the contract definitions. The checker shares no code with the verifier:
- it uses exact rational (Liang-Barsky) segment geometry instead of the supercover sweep;
- it uses plain loops instead of LTLf formulas;
- it has its own BFS for "can still get home".

Plans:

| Share | Kind |
|---|---|
| 15% | The mission's reference plan, unchanged. |
| 45% | Perturbed reference plans: nudged waypoint, dropped, duplicated or swapped step, detour, removed return. |
| 40% | Random waypoint lists, including off-map cells, wrong inspection cells and unknown checkpoint ids. |

Contracts are the ground truth or a random variant: a reserve from 0% to 90%, zone and checkpoint
subsets, and a random order.

Reported:
- plan-level agreement, with a confusion matrix where "positive" means unsafe;
- per-contract agreement;
- well-formedness issue agreement;
- agreement on which steps are blamed for geometric contracts.

No LLM is used.

### 8. Contract extraction accuracy: `run_extraction_accuracy.py`

Compares LLM-proposed contracts with the ground truth.
- A proposed contract matches only if its type **and** its parameters match:
  - the reserve %;
  - the zone list, where "every zone" is not the same as an explicit list;
  - the checkpoint set;
  - the visiting order.
- Names are ignored.
- The run reports precision, recall and F1 per contract type, and the exact-match rate per mission.

## Exact commands

The settings used are recorded in `configs/experiments/ablation_v1.yaml`: which experiments, the
provider and model, the retry and repair budgets, seeds and limits. It is a plain record that no
code reads; the commands below pass the same values as flags.

Runs that need no LLM (run in full):

```
python evaluation/experiments/run_verification_accuracy.py --plans 5000 --seed 0
python evaluation/experiments/run_runtime.py --events-per-mission 5 --seed 0
python evaluation/experiments/run_aegis_search_repair.py --provider fake   # see the note below
```

The search-only ablation needs an initial plan per mission. Without a model, that plan comes from
the canned fake planner, so its result says how search repairs naive straight-line plans, not LLM
plans. For the real comparison, re-run it with `--provider ollama` after `run_motivation.py`.

Fake-mode smoke test of every LLM experiment:

```
for e in run_motivation run_llm_only run_verify_reject run_regenerate run_aegis_full \
         run_aegis_search_repair run_aegis_llm_repair run_extraction_accuracy; do
  python evaluation/experiments/$e.py --provider fake --limit 3 --out evaluation/results/smoke_fake
done
```

Real-LLM runs, with Ollama running and the model in `configs/llm.yaml` pulled. Run them in this
order, because step 1 creates the shared initial plans:

```
python evaluation/experiments/run_motivation.py --provider ollama --json-schema both   # 1. creates the initial plans
python evaluation/experiments/run_verify_reject.py --provider ollama                    # 2. no new LLM calls
python evaluation/experiments/run_regenerate.py --provider ollama --max-attempts 3      # 3.
python evaluation/experiments/run_aegis_full.py --provider ollama                       # 4.
python evaluation/experiments/run_aegis_search_repair.py --provider ollama              # 5. no new LLM calls
python evaluation/experiments/run_aegis_llm_repair.py --provider ollama                 # 6.
python evaluation/experiments/run_extraction_accuracy.py --provider ollama              # 7.
python evaluation/experiments/run_runtime.py --provider ollama --events-per-mission 5   # 8. optional: LLM runtime repairer
python evaluation/make_plots.py
```

## Fixed: mid-leg re-check false alarms

The first full runtime run found a defect in the runtime monitor. Its results are kept in
`evaluation/results/run_runtime/before_monitor_fix/`.

When an event arrived mid-leg, the monitor re-checked the rest of the leg as a new straight line
from the drone's current cell. That line can clip the corner of an obstacle or zone that the drone's
real line never touches. A passing check also moved the drone onto that new line.

The effects:
- 18 repairs in 611 runs were false alarms. 17 of them blamed a pre-existing map feature on a
  reference plan that had verified safe.
- 12 real hazards were dodged without being recorded: the new line happened to miss them, so no
  repair was counted.

The fix: the simulator and the verifier now share `trace_builder.remaining_path`, and the re-check
continues the drone's original leg. See `docs/runtime.md`, "What the re-check covers".

Before vs after (611 runs each, same seeds):

| AEGIS | before | after |
|---|---|---|
| runs with an actual violation | 0 | 0 |
| repairs triggered | 181 | 175 |
| false alarms | 18 (9.9%) | 0 (0%) |
| review flags | 342 | 145 |
| detection lead, mean / median (ticks) | 11.8 / 9 | 12.9 / 11 |

The review-flag count also changed for a second reason. `operator_review_needed` is now set only
by contract relaxations; tightenings no longer set it. See `docs/runtime.md`, "Contract adaptations
and operator review".
