# Research gap

This note positions AEGIS against **families** of approaches. It deliberately names no specific
papers. Add citations from your own literature review; the claims below about each family are
stated at the level the evaluation in this repository can support or test.

## The problem

Large language models can turn a plain-English instruction into a mission plan. Their plans are
not reliable, though: they cut corners through no-fly zones, forget the battery reserve, skip or
reorder checkpoints, or produce output that does not parse at all. For a drone, one unsafe plan
can be one too many.

## What existing families of approaches do, and what they leave open

| Family | What it gives | What it leaves open |
|---|---|---|
| **LLM-only planning** (prompting, structured or JSON output) | Fast, flexible plans from natural language. | No guarantee: nothing checks the plan. A schema constrains the format, not safety. |
| **Verify and reject** (the plan is checked once by a formal or rule-based checker) | Unsafe plans are not flown. | A rejected plan is simply lost: the operator gets "no" and no fix. The check happens once, before take-off; the world can change mid-flight. |
| **Verify and regenerate** (the counterexample goes back to the LLM, which writes a whole new plan; the "As You Wish" style baseline in `aegis/repair/loop.py`) | The LLM gets a chance to fix its plan. | Each attempt is a whole new plan. Safe parts of the plan may not survive (low preservation), new violations can appear, and every attempt costs a full LLM call with no bound on convergence. |
| **Classical planning or search only** | Provably safe paths for geometric constraints. | It needs a formal goal specification, which is what the natural-language instruction was supposed to replace. Mission semantics such as coverage and order come from the operator's words. |
| **Runtime monitoring and geofencing** | Catches violations during flight. | It usually stops or returns home. It does not repair the remaining mission against the same contracts the plan was verified with, and it does not say which of the operator's requirements were changed. |

## The gap AEGIS targets

One pipeline in which:

1. **The operator's intent becomes explicit, confirmed contracts.** The contracts are a small DSL
   compiled to LTLf. They are proposed by the LLM but confirmed by a human, and they are hashed.
2. **A deterministic verifier is the only authority**, both before and during flight. It returns
   counterexamples with per-step blame, not just pass/fail.
3. **Repair is targeted.**
   - Each violation is localised to a dependency window.
   - Geometric violations go to search; semantic ones (coverage, order) go to the LLM.
   - The fix is spliced in under locks, so the verified-safe parts of the plan are preserved.
   - The full verifier re-checks every candidate.
4. **The same contracts and verifier run at runtime.**
   - The monitor re-checks exactly the path the drone will fly.
   - It repairs the remaining plan when an event makes it unsafe.
   - It records every contract adaptation. Relaxations, where something the operator asked for is
     no longer checked, are flagged for review.

## How the evaluation tests the claim

`experiments.md` describes the experiments. Their results support or refute the claims above; the
design alone does not establish them.

- **Motivation:** how often do LLM-only plans fail to parse or break contracts?
- **Comparison:** success, preservation and LLM calls for verify-and-reject, full regeneration and
  AEGIS, all starting from the same initial plan. Two ablations (search-only and LLM-only repair)
  isolate the routing.
- **Runtime:** actual violations, detection lead, false alarms and review flags for AEGIS vs no
  monitor vs pre-flight-only.
- **Verifier trust:** agreement with an independent checker written from the contract definitions.

The LLM experiments have so far run only in fake mode, as smoke tests. Until they run with a real
model, the claims about planning and repair quality are untested.

The runtime and verification results available now are in `evaluation/results/`.
