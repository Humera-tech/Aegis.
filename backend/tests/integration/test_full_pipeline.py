"""End-to-end pipeline test: the orchestrator's stages, in fake mode (canned replies, no network)."""

from __future__ import annotations

import pytest

from aegis.contracts.templates import Sequencing
from aegis.core.errors import PlanNotReadyError, UnconfirmedContractsError
from aegis.llm.client import LLMConfig, create_provider
from aegis.llm.providers.canned import canned_reply
from aegis.llm.providers.fake import FakeLLM
from aegis.pipeline.config import Settings, SimulatorSettings, load_settings
from aegis.pipeline.orchestrator import Orchestrator, Stage
from aegis.repair.loop import RepairConfig, RepairLoop
from aegis.repair.llm_repairer import LLMRepairer
from aegis.runtime.events import load_scenario
from aegis.runtime.monitor import MissionOutcome
from tests.helpers import inspect, plan, rtb


def settings() -> Settings:
    return Settings(llm=LLMConfig(provider="fake", log_dir=None), repair=RepairConfig(),
                    simulator=SimulatorSettings(default_tick_delay_ms=0))


def test_pipeline_waits_for_operator_then_runs_every_stage():
    progress = []
    orch = Orchestrator(settings(), progress=progress.append)
    mission = orch.create_mission("small_field", "Inspect C1 then C2 and return to base.")

    first = orch.run(mission)  # no operator: stops, never auto-confirms
    assert first.waiting_for_confirmation and not mission.contracts_confirmed and mission.contracts
    with pytest.raises(UnconfirmedContractsError):
        orch.plan(mission)

    messages = []
    out = orch.run(mission, operator=lambda proposal: proposal.proposed,
                   scenario=load_scenario("obstacle_on_route"), on_message=messages.append)
    assert out.stage == Stage.RESULTS and out.run.metrics.outcome == MissionOutcome.COMPLETED
    assert not out.verification.passed and out.repair.accepted  # the canned plan clips O1 / R1; A* fixes it
    assert [p.version for p in mission.plans] == [1, 2] and mission.plans[1].source.value == "repair"
    assert messages[-1]["type"] == "outcome" and any(m["type"] == "detection" for m in messages)

    stages = [(p.stage.value, p.status) for p in progress]
    order = ["extract", "await_confirmation", "plan", "verify", "repair", "ready", "execute", "results"]
    firsts = [next(i for i, (s, _) in enumerate(stages) if s == name) for name in order]
    assert firsts == sorted(firsts)
    assert ("await_confirmation", "waiting") in stages and ("results", "completed") in stages


def test_execute_refuses_a_plan_that_is_not_verified():
    orch = Orchestrator(settings())
    mission = orch.create_mission("small_field", "Inspect C1 then C2 and return to base.")
    orch.extract(mission)
    orch.confirm(mission)
    with pytest.raises(PlanNotReadyError, match="no plan"):
        orch.execute(mission)
    orch.plan(mission)
    with pytest.raises(PlanNotReadyError, match="repair it"):
        orch.execute(mission)


@pytest.mark.parametrize("map_id, instruction", [
    ("small_field", "Inspect C1 then C2 and return to base."),
    ("urban_block", "Inspect all checkpoints, keep 25% battery."),
    ("corridor", "Inspect every checkpoint and come back."),
])
def test_fake_mode_works_on_every_sample_map(map_id, instruction):
    orch = Orchestrator(settings())
    mission = orch.create_mission(map_id, instruction)
    out = orch.run(mission, operator=lambda p: p.proposed)
    assert out.stage == Stage.RESULTS and out.run.metrics.outcome == MissionOutcome.COMPLETED
    assert out.run.metrics.checkpoints_done == out.run.metrics.checkpoints_planned


def test_canned_replies_follow_the_instruction():
    orch = Orchestrator(settings())
    m = orch.create_mission("urban_block", "Inspect C3 before C1, keep 30% battery.")
    contracts = orch.extract(m).proposal.proposed
    by_type = {c.type.value: c for c in contracts}
    assert by_type["battery_reserve"].min_percent == 30
    assert by_type["waypoint_coverage"].checkpoints == ["C3", "C1"]
    assert by_type["sequencing"].order == ["C3", "C1"]
    orch.confirm(m)
    targets = [a.target for a in orch.plan(m).plan.actions if a.target]
    assert targets == ["C3", "C1"]
    with pytest.raises(Exception, match="no canned reply"):
        canned_reply("some other system prompt", "x")


def test_canned_llm_repair_fixes_an_ordering_violation(grid):
    """Ordering problems go to the LLM repairer; in fake mode the canned reply supplies the steps."""
    contracts = [Sequencing(order=["C1", "C2"])]
    wrong = plan(inspect("C2", 6, 6), inspect("C1", 1, 6), rtb())
    repairer = LLMRepairer(create_provider(LLMConfig(provider="fake", log_dir=None)))
    out = RepairLoop(grid, contracts, llm_repairer=repairer).run(wrong)
    assert out.accepted and "llm" in out.metrics.methods_used
    targets = [a.target for a in out.final_plan.actions if a.target]
    assert targets.index("C1") < targets.index("C2")


def test_fake_provider_from_config_never_runs_out_but_scripted_fake_does():
    canned = create_provider(LLMConfig(provider="fake"))
    assert isinstance(canned, FakeLLM) and canned.fallback is not None
    strict = FakeLLM()
    with pytest.raises(Exception, match="no scripted response"):
        strict.generate("s", "u")


def test_settings_load_from_yaml_and_env(tmp_path):
    s = load_settings(env={"LLM_PROVIDER": "fake", "SIM_SEED": "9", "DATABASE_URL": "sqlite:///:memory:"})
    assert s.fake_mode and s.simulator.default_seed == 9 and s.api.database_url == "sqlite:///:memory:"
    assert s.repair.max_attempts == 3 and s.simulator.max_tick_delay_ms == 5000
    assert s.api.cors_origins == ["http://localhost:5173"]
