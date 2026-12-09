"""Evaluation metrics (evaluation/metrics/*)."""

import pytest

from evaluation.metrics.efficiency import efficiency
from evaluation.metrics.extraction_accuracy import contract_key, extraction_scores
from evaluation.metrics.invalid_plan_rate import invalid_plan_rate
from evaluation.metrics.preservation import preservation
from evaluation.metrics.repair_success import repair_success
from evaluation.metrics.runtime_detection import lead_histogram, runtime_detection
from evaluation.metrics.stats import mean_ci, median, proportion, t975, wilson
from evaluation.metrics.verification_accuracy import confusion, verification_accuracy


def test_wilson_matches_published_values():
    w = wilson(5, 10)
    assert w["rate"] == 0.5
    assert w["ci_low"] == pytest.approx(0.2366, abs=1e-4) and w["ci_high"] == pytest.approx(0.7634, abs=1e-4)
    w0 = wilson(0, 20)  # never a negative or degenerate interval at the edges
    assert w0["ci_low"] == 0.0 and 0.1 < w0["ci_high"] < 0.2
    assert wilson(0, 0)["rate"] is None
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_mean_ci_uses_student_t():
    m = mean_ci([1, 2, 3, None])
    assert m["n"] == 3 and m["mean"] == 2 and m["sd"] == pytest.approx(1.0)
    assert m["ci_high"] - 2 == pytest.approx(4.303 / 3 ** 0.5, abs=1e-3)
    assert mean_ci([4])["ci_low"] is None and mean_ci([])["mean"] is None
    assert t975(1) == 12.706 and t975(1000) == pytest.approx(1.96, abs=1e-3)
    assert median([3, 1, 2, None]) == 2 and median([1, 2]) == 1.5 and median([]) is None
    assert proportion([True, False, None])["n"] == 2


def test_invalid_plan_rate_separates_parse_failures_from_violations():
    rows = [
        {"parse_ok": True, "parse_ok_after_retries": True, "violates": False, "violated_types": []},
        {"parse_ok": True, "parse_ok_after_retries": True, "violates": True, "violated_types": ["no_fly_zone", "no_fly_zone"]},
        {"parse_ok": False, "parse_ok_after_retries": True, "violates": True, "violated_types": ["battery_reserve"]},
        {"parse_ok": False, "parse_ok_after_retries": False, "violates": None, "violated_types": []},
    ]
    r = invalid_plan_rate(rows)
    assert r["unparseable_first_try"]["k"] == 2 and r["unparseable_after_retries"]["k"] == 1
    assert (r["violating_given_parsed"]["k"], r["violating_given_parsed"]["n"]) == (2, 3)
    assert r["invalid_overall"]["k"] == 3
    assert r["violation_type_counts"] == {"battery_reserve": 1, "no_fly_zone": 1}  # once per plan


def test_repair_success_efficiency_and_preservation():
    rows = [
        {"success": True, "initially_valid": True, "attempts": 0, "llm_calls": 0, "latency_s": 0.1, "preservation_lcs": 1.0},
        {"success": True, "initially_valid": False, "attempts": 2, "llm_calls": 1, "latency_s": 1.0,
         "preservation_lcs": 0.8, "preservation_locked": 0.6, "steps_added": 2, "steps_removed": 1},
        {"success": False, "initially_valid": False, "attempts": 4, "llm_calls": 3, "latency_s": 2.0,
         "preservation_lcs": 0.1, "steps_added": 9, "steps_removed": 5},
        {"success": False, "initially_valid": False, "attempts": None},  # no initial plan at all
    ]
    rs = repair_success(rows)
    assert rs["success"]["k"] == 2 and rs["success"]["n"] == 4
    assert (rs["success_when_repair_needed"]["k"], rs["success_when_repair_needed"]["n"]) == (1, 3)
    assert rs["attempts"]["mean"] == 3 and rs["attempts_when_successful"]["mean"] == 2
    e = efficiency(rows)
    assert e["llm_calls_total"] == 4 and e["latency_s_median"] == 1.0
    p = preservation(rows)  # only repaired AND successful plans: the unchanged plan would be a free 100%
    assert p["n"] == 1 and p["preservation_lcs"]["mean"] == 0.8 and p["steps_added"]["mean"] == 2
    assert preservation(rows, only_successful=False)["n"] == 2


def _run(**kw):
    base = {"actual_violations": 0, "outcome": "completed", "detection_lead_ticks": None, "checkpoints_done": 2,
            "checkpoints_planned": 2, "extra_battery_used": 0.0, "repair_triggered": False,
            "operator_review_needed": False, "would_violate_unmonitored": False}
    return {**base, **kw}


def test_runtime_detection_false_alarms_count_only_needless_repairs():
    rows = [
        _run(repair_triggered=True, would_violate_unmonitored=True, detection_lead_ticks=3),
        _run(repair_triggered=True, would_violate_unmonitored=False, detection_lead_ticks=1),  # false alarm
        _run(),
        _run(actual_violations=2, outcome="crashed", checkpoints_done=1, would_violate_unmonitored=True),
    ]
    r = runtime_detection(rows)
    assert (r["false_alarm_rate"]["k"], r["false_alarm_rate"]["n"]) == (1, 2)
    assert r["runs_with_violation"]["k"] == 1 and r["violations_total"] == 2
    assert r["outcomes"] == {"completed": 3, "crashed": 1}
    assert r["checkpoint_completion"]["mean"] == pytest.approx(0.875)
    assert lead_histogram(rows) == {1: 1, 3: 1}


def test_verification_confusion_treats_unsafe_as_positive():
    c = confusion([(False, False), (True, True), (False, True), (True, False)])
    assert (c["tp"], c["tn"], c["fp"], c["fn"]) == (1, 1, 1, 1)
    assert c["agreement"]["rate"] == 0.5 and c["precision"] == 0.5 and c["recall"] == 0.5
    acc = verification_accuracy([
        {"verifier_passed": False, "reference_passed": False, "steps_agree": True,
         "per_contract": {"no_fly_zone": [[False, False]], "return_to_base": [[True, True]]}},
    ])
    assert acc["plan_level"]["agreement"]["rate"] == 1.0
    assert set(acc["contract_level"]) == {"no_fly_zone", "return_to_base"}


def test_extraction_scores_match_on_meaning_not_names():
    truth = [{"type": "obstacle_avoidance", "name": "a"}, {"type": "battery_reserve", "min_percent": 25},
             {"type": "waypoint_coverage", "checkpoints": ["C2", "C1"]}, {"type": "sequencing", "order": ["C1", "C2"]}]
    got = [{"type": "obstacle_avoidance", "name": "other"}, {"type": "battery_reserve", "min_percent": 20},
           {"type": "waypoint_coverage", "checkpoints": ["C1", "C2"]}, {"type": "sequencing", "order": ["C2", "C1"]},
           {"type": "return_to_base"}]
    s = extraction_scores([{"truth": truth, "extracted": got}, {"truth": truth[:1], "extracted": None}])
    pt = s["per_type"]
    assert pt["obstacle_avoidance"]["tp"] == 1 and pt["obstacle_avoidance"]["fn"] == 1  # 2nd mission failed
    assert pt["battery_reserve"]["precision"] == 0 and pt["battery_reserve"]["recall"] == 0  # 20 != 25
    assert pt["waypoint_coverage"]["f1"] == 1.0                                              # order ignored
    assert pt["sequencing"]["tp"] == 0                                                       # order matters
    assert pt["return_to_base"]["fp"] == 1 and pt["return_to_base"]["recall"] is None
    assert s["exact_match_rate"] == 0 and s["extraction_failed"] == 1
    assert contract_key({"type": "no_fly_zone"}) != contract_key({"type": "no_fly_zone", "zones": ["Z1"]})
