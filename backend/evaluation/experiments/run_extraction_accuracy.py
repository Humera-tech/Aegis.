"""Contract extraction accuracy: LLM-proposed contracts vs each mission's ground-truth contracts.

Precision / recall / F1 per contract type, and the share of missions extracted exactly. A contract
matches only if its type AND parameters match (reserve %, zone list, checkpoint list, visiting
order); names and descriptions are ignored (evaluation/metrics/extraction_accuracy.py).

    python evaluation/experiments/run_extraction_accuracy.py --provider ollama [--tier adversarial] [--limit 10]
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from aegis.contracts.extractor import ContractExtractor  # noqa: E402
from aegis.core.errors import LLMError  # noqa: E402
from evaluation.common import RunDir, by_tier, done, llm_config, load_missions, make_provider, model_name, parser  # noqa: E402
from evaluation.metrics.extraction_accuracy import contract_key, extraction_scores  # noqa: E402


def main() -> None:
    args = parser(__doc__.splitlines()[0]).parse_args()
    cfg = llm_config(args.provider, args.model)
    extractor = ContractExtractor(make_provider(cfg), max_retries=cfg.max_retries, temperature=cfg.temperature,
                                  use_json_schema=cfg.use_json_schema)
    run = RunDir(args.out, "run_extraction_accuracy")
    rows = []
    for m in load_missions(args.tier, args.limit):
        truth = [c.model_dump(mode="json") for c in m.contracts]
        t0 = time.perf_counter()
        try:
            res = extractor.extract(m.instruction, m.grid, m.drone, run_id=m.id)
            got, calls, err = [c.model_dump(mode="json") for c in res.proposal.proposed], len(res.attempts), ""
        except LLMError as exc:
            got, calls, err = None, len(getattr(exc, "attempts", []) or []) or 1, str(exc)[:300]
        missing = [repr(k) for k in map(contract_key, truth)
                   if got is None or k not in [contract_key(c) for c in got]]
        extra = [repr(contract_key(c)) for c in got or [] if contract_key(c) not in map(contract_key, truth)]
        rows.append({"mission_id": m.id, "tier": m.tier, "adversarial_kind": m.adversarial_kind or "",
                     "instruction": m.instruction, "truth": truth, "extracted": got, "missing": missing,
                     "extra": extra, "llm_calls": calls, "latency_s": round(time.perf_counter() - t0, 4), "error": err})
        print(f"{m.id:16s} missing={len(missing)} extra={len(extra)}", flush=True)
    run.write_rows(rows)
    run.write_summary({"provider": cfg.provider, "model": model_name(cfg), "overall": extraction_scores(rows),
                       "by_tier": {t: extraction_scores(rs) for t, rs in by_tier(rows).items()}})
    run.write_snapshot(args, cfg)
    done(run)


if __name__ == "__main__":
    main()
