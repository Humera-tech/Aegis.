"""Make the evaluation figures (PNG) from the latest run of each experiment.

    python evaluation/make_plots.py [--results evaluation/results] [--out evaluation/results/plots]

Figures (each skipped, with a message, if its experiment has not been run):
    invalid_plan_rate_by_tier.png     run_motivation: invalid first plans by tier, JSON schema on vs off
    success_rate_by_method.png        verify-reject vs regenerate vs AEGIS (+ ablations), with 95% CI
    preservation_by_method.png        preservation_lcs and steps added, per repair method
    llm_calls_by_method.png           LLM calls after the shared initial plan, per method
    runtime_violations_by_method.png  share of runtime runs with an actual violation, per approach and source
    detection_lead_histogram.png      AEGIS detection lead (ticks before the violating state)

A figure built from a run with the FAKE provider says so in its title: those numbers come from canned
replies and only show that the pipeline works; they say nothing about any language model.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
RESULTS = BACKEND / "evaluation" / "results"

# Reference categorical palette, fixed order (validated: CVD dE >= 12.6, normal >= 28.1 on white).
# Two slots sit below 3:1 contrast on white, so every bar carries a visible value label.
SERIES = ["#257de0", "#f47230", "#00b894"]
TEXT, TEXT_2, GRID, SURFACE = "#191919", "#666666", "#e6e6e6", "#ffffff"
TIERS = ["easy", "medium", "hard", "adversarial"]
METHODS = [  # (experiment folder, label)
    ("run_verify_reject", "verify + reject"),
    ("run_regenerate", "full regeneration"),
    ("run_aegis_full", "AEGIS"),
    ("run_aegis_search_repair", "AEGIS search-only"),
    ("run_aegis_llm_repair", "AEGIS LLM-only"),
]
APPROACHES = [("aegis", "AEGIS"), ("no_monitor", "no monitor"), ("preflight_only", "pre-flight only")]


def latest(results: Path, experiment: str) -> dict | None:
    runs = sorted((results / experiment).glob("*/summary.json"))
    return json.loads(runs[-1].read_text(encoding="utf-8")) if runs else None


def style() -> None:
    plt.rcParams.update({
        "figure.facecolor": SURFACE, "axes.facecolor": SURFACE, "savefig.facecolor": SURFACE,
        "axes.edgecolor": GRID, "axes.labelcolor": TEXT_2, "xtick.color": TEXT_2, "ytick.color": TEXT_2,
        "text.color": TEXT, "axes.grid": True, "grid.color": GRID, "grid.linewidth": 0.8,
        "axes.spines.top": False, "axes.spines.right": False, "axes.spines.left": False,
        "axes.axisbelow": True, "font.size": 10, "axes.titlesize": 12, "axes.titleweight": "bold",
        "legend.frameon": False,
    })


def fake_note(*summaries: dict | None) -> str:
    providers = {s.get("provider") for s in summaries if s and s.get("provider")}
    return "\nFAKE provider (canned replies): pipeline smoke test, not a model result" if "fake" in providers else ""


def _ci(block: dict, key: str = "rate") -> tuple[float, float, float]:
    v = block[key] or 0.0
    lo = block.get("ci_low")
    hi = block.get("ci_high")
    return v, max(0.0, v - lo) if lo is not None else 0.0, max(0.0, hi - v) if hi is not None else 0.0


def _label(ax, bars, values, fmt, tops=None) -> None:
    """Value above each bar (above its error bar, if any); "no data" where the value is missing."""
    for i, (b, v) in enumerate(zip(bars, values)):
        y = b.get_height() + (tops[i] if tops else 0.0)
        ax.annotate("no data" if v is None else fmt(v), (b.get_x() + b.get_width() / 2, y), xytext=(0, 3),
                    textcoords="offset points", ha="center", va="bottom", fontsize=8,
                    color=TEXT_2 if v is None else TEXT)


def _save(fig, out: Path, name: str) -> Path:
    p = out / name
    fig.tight_layout()
    fig.savefig(p, dpi=150)
    plt.close(fig)
    print(f"wrote {p}")
    return p


def grouped(ax, groups: list[str], series: list[tuple[str, list, list]], fmt, ylim=None) -> None:
    """series: (label, values, [(err_low, err_high)]); bars separated by a 2px surface gap."""
    n = len(series)
    width = 0.8 / n
    for i, (label, vals, errs) in enumerate(series):
        xs = [g + (i - (n - 1) / 2) * width for g in range(len(groups))]
        heights = [v or 0.0 for v in vals]
        bars = ax.bar(xs, heights, width, color=SERIES[i], label=label, edgecolor=SURFACE, linewidth=1)
        if errs:
            ax.errorbar(xs, heights, yerr=[[e[0] for e in errs], [e[1] for e in errs]], fmt="none",
                        ecolor=TEXT_2, elinewidth=1, capsize=2)
        _label(ax, bars, vals, fmt, [e[1] for e in errs] if errs else None)
    ax.set_xticks(range(len(groups)), groups)
    ax.set_xlim(-0.6, max(len(groups), 4) - 0.4)  # few groups: keep bars narrow instead of stretching them
    ax.grid(axis="x", visible=False)
    if ylim:
        ax.set_ylim(*ylim)
    else:  # counts and means of counts: anchored at 0
        ax.set_ylim(0, max(1.0, ax.get_ylim()[1] * 1.1))
    if n > 1:
        ax.legend(loc="upper center", ncols=n, bbox_to_anchor=(0.5, -0.16))


def single(ax, labels: list[str], blocks: list[dict | None], key: str, fmt, ylim=None) -> None:
    vals, errs = [], []
    for b in blocks:
        if b is None or b.get(key) is None:
            vals.append(None)
            errs.append((0, 0))
        else:
            v, lo, hi = _ci(b, key)
            vals.append(v)
            errs.append((lo, hi))
    grouped(ax, labels, [("", vals, errs)], fmt, ylim)


pct = lambda v: f"{v:.0%}"  # noqa: E731
num = lambda v: f"{v:.2f}"  # noqa: E731


# --------------------------------------------------------------------------- figures


def plot_invalid_rate(results: Path, out: Path) -> Path | None:
    s = latest(results, "run_motivation")
    if not s:
        return None
    modes = [m for m in ("schema_on", "schema_off") if m in s]
    groups = [t for t in TIERS if any(t in s[m]["by_tier"] for m in modes)]
    series = []
    for m in modes:
        blocks = [s[m]["by_tier"].get(t, {}).get("invalid_overall") for t in groups]
        vals = [b["rate"] if b else None for b in blocks]
        errs = [(_ci(b)[1], _ci(b)[2]) if b else (0, 0) for b in blocks]
        series.append((f"JSON schema {'on' if m == 'schema_on' else 'off'}", vals, errs))
    fig, ax = plt.subplots(figsize=(9, 4.6))
    grouped(ax, groups, series, pct, (0, 1.15))
    ax.set_ylabel("first plans unparseable or unsafe")
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    ax.set_title(f"LLM-only planning: invalid plans by tier ({s.get('model')})" + fake_note(s), loc="left")
    return _save(fig, out, "invalid_plan_rate_by_tier.png")


def _methods(results: Path) -> list[tuple[str, dict]]:
    return [(label, s) for exp, label in METHODS if (s := latest(results, exp))]


def plot_success(results: Path, out: Path) -> Path | None:
    ms = _methods(results)
    if not ms:
        return None
    fig, ax = plt.subplots(figsize=(9, 4.4))
    single(ax, [l for l, _ in ms], [s["overall"]["repair_success"]["success"] for _, s in ms], "rate", pct, (0, 1.15))
    ax.set_ylabel("missions ending with a verified plan")
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    n = ms[0][1]["overall"]["repair_success"]["n"]
    ax.set_title(f"Success rate from the same initial plans (n = {n}, 95% CI)" + fake_note(*(s for _, s in ms)), loc="left")
    return _save(fig, out, "success_rate_by_method.png")


def plot_preservation(results: Path, out: Path) -> Path | None:
    ms = [(l, s) for l, s in _methods(results) if l != "verify + reject"]
    if not ms:
        return None
    fig, (a1, a2) = plt.subplots(1, 2, figsize=(12, 4.6))
    labels = [l for l, _ in ms]
    single(a1, labels, [s["overall"]["preservation"]["preservation_lcs"] for _, s in ms], "mean", pct, (0, 1.15))
    a1.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    a1.set_title("Original steps kept (LCS), repaired plans only", loc="left")
    single(a2, labels, [s["overall"]["preservation"]["steps_added"] for _, s in ms], "mean", num)
    a2.set_title("Steps added", loc="left")
    for ax in (a1, a2):
        ax.tick_params(axis="x", labelrotation=15)
    fig.suptitle("Preservation of the initial plan (mean, 95% CI)" + fake_note(*(s for _, s in ms)),
                 x=0.01, ha="left", fontweight="bold")
    return _save(fig, out, "preservation_by_method.png")


def plot_llm_calls(results: Path, out: Path) -> Path | None:
    ms = [(l, s) for l, s in _methods(results) if l != "verify + reject"]
    if not ms:
        return None
    fig, ax = plt.subplots(figsize=(9, 4.4))
    single(ax, [l for l, _ in ms], [s["overall"]["efficiency"]["llm_calls"] for _, s in ms], "mean", num)
    ax.set_ylabel("LLM calls per mission")
    ax.set_title("LLM calls after the shared initial plan (mean, 95% CI)" + fake_note(*(s for _, s in ms)), loc="left")
    return _save(fig, out, "llm_calls_by_method.png")


def plot_runtime(results: Path, out: Path) -> Path | None:
    s = latest(results, "run_runtime")
    if not s:
        return None
    sources = [x for x in ("scenario", "incident", "random") if x in s["by_source"]]
    names = {"scenario": "runtime scenarios", "incident": "incident-type scenarios", "random": "random events"}
    groups = [f"{names[x]}\n(n = {s['by_source'][x]['aegis']['n']})" for x in sources]
    series = []
    for a, label in APPROACHES:
        blocks = [s["by_source"][x][a]["runs_with_violation"] for x in sources]
        series.append((label, [b["rate"] for b in blocks], [(_ci(b)[1], _ci(b)[2]) for b in blocks]))
    fig, ax = plt.subplots(figsize=(9, 5))
    grouped(ax, groups, series, pct, (0, 1.15))
    ax.set_ylabel("runs with an actual violation")
    ax.yaxis.set_major_formatter(matplotlib.ticker.PercentFormatter(1.0))
    ax.set_title("Runtime: violations that actually happened (95% CI)", loc="left")
    return _save(fig, out, "runtime_violations_by_method.png")


def plot_lead(results: Path, out: Path) -> Path | None:
    s = latest(results, "run_runtime")
    if not s or not s.get("aegis_detection_lead_histogram"):
        return None
    hist = {int(k): v for k, v in s["aegis_detection_lead_histogram"].items()}
    edges = [1, 2, 3, 4, 6, 11, 21, 41, 10**9]
    labels = ["1", "2", "3", "4-5", "6-10", "11-20", "21-40", "41+"]
    counts = [sum(v for k, v in hist.items() if lo <= k < hi) for lo, hi in zip(edges, edges[1:])]
    fig, ax = plt.subplots(figsize=(8, 4))
    bars = ax.bar(range(len(counts)), counts, 0.8, color=SERIES[0], edgecolor=SURFACE, linewidth=1)
    _label(ax, bars, counts, str)
    ax.set_xticks(range(len(labels)), labels)
    ax.grid(axis="x", visible=False)
    ax.set_xlabel("ticks between detection and the violating state (1 tick = 1 cell or 1 inspection)")
    ax.set_ylabel("AEGIS runs")
    med = s["overall"]["aegis"]["detection_lead_ticks_median"]
    ax.set_title(f"AEGIS detection lead (n = {sum(counts)}, median {med:g} ticks)", loc="left")
    return _save(fig, out, "detection_lead_histogram.png")


FIGURES = [plot_invalid_rate, plot_success, plot_preservation, plot_llm_calls, plot_runtime, plot_lead]


def make_all(results: Path = RESULTS, out: Path | None = None) -> list[Path]:
    style()
    out = out or results / "plots"
    out.mkdir(parents=True, exist_ok=True)
    made = []
    for fig in FIGURES:
        p = fig(results, out)
        if p is None:
            print(f"skipped {fig.__name__}: its experiment has no results in {results}")
        else:
            made.append(p)
    return made


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Make the evaluation figures from the latest results.")
    ap.add_argument("--results", type=Path, default=RESULTS)
    ap.add_argument("--out", type=Path, default=None, help="default: <results>/plots")
    args = ap.parse_args(argv)
    make_all(args.results, args.out)


if __name__ == "__main__":
    sys.exit(main())
