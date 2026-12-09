"""API tests: FastAPI TestClient, fake LLM mode, temporary SQLite database. No network."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from aegis.llm.client import BACKEND_DIR, LLMConfig
from aegis.llm.providers.fake import FakeLLM
from aegis.pipeline.config import ApiSettings, Settings, SimulatorSettings, load_settings
from aegis.repair.loop import RepairConfig
from api.main import OPENAPI_PATH, create_app

INSTRUCTION = "Inspect C1 then C2 and return to base."


def make_settings(tmp_path, **api) -> Settings:
    return Settings(
        llm=LLMConfig(provider="fake", log_dir=None),
        repair=RepairConfig(),  # no repair log file
        simulator=SimulatorSettings(default_tick_delay_ms=0),
        api=ApiSettings(database_url=f"sqlite:///{(tmp_path / 'aegis.db').as_posix()}", **api),
    )


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(make_settings(tmp_path))) as c:
        yield c


def ok(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def err(response, status, code=None):
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"error", "message", "details"}, body
    if code:
        assert body["error"] == code, body
    return body


def ready_mission(client, map_id="small_field", instruction=INSTRUCTION) -> str:
    """create -> extract -> confirm -> plan -> repair (if needed); returns the mission id."""
    mid = ok(client.post("/missions", json={"map_id": map_id, "instruction": instruction}), 201)["id"]
    ok(client.post(f"/missions/{mid}/contracts/extract"))
    ok(client.post(f"/missions/{mid}/contracts/confirm"))
    ok(client.post(f"/missions/{mid}/plan"))
    if not ok(client.post(f"/missions/{mid}/verify"))["passed"]:
        assert ok(client.post(f"/missions/{mid}/repair"))["status"] == "accepted"
    return mid


def watch(client, run_id) -> list[dict]:
    msgs = []
    with client.websocket_connect(f"/ws/runs/{run_id}") as ws:
        while True:
            try:
                msgs.append(ws.receive_json())
            except WebSocketDisconnect:
                break
            if msgs[-1]["type"] == "outcome":
                break
    return msgs


# ----------------------------------------------------------------------------- happy path


def test_full_happy_path_through_every_endpoint(client):
    health = ok(client.get("/health"))
    assert health["fake_mode"] and health["llm_provider"] == "fake" and health["llm_available"]

    maps = ok(client.get("/maps"))
    assert {m["id"] for m in maps} == {"small_field", "urban_block", "corridor"}
    small = ok(client.get("/maps/small_field"))
    assert small["map"]["width"] == 8 and small["map"]["checkpoints"][0]["id"] == "C1"
    scenarios = ok(client.get("/scenarios"))
    assert len(scenarios) == 6 and {"obstacle_on_route", "zone_closes_over_checkpoint"} <= {s["id"] for s in scenarios}

    mission = ok(client.post("/missions", json={"map_id": "small_field", "instruction": INSTRUCTION}), 201)
    mid = mission["id"]
    assert mission["status"] == "draft" and mission["contracts"] == [] and not mission["contracts_confirmed"]
    assert [m["id"] for m in ok(client.get("/missions"))] == [mid]
    assert ok(client.get(f"/missions/{mid}"))["instruction"] == INSTRUCTION

    extracted = ok(client.post(f"/missions/{mid}/contracts/extract"))
    assert extracted["proposal"]["confirmed"] is False and not extracted["mission"]["contracts_confirmed"]
    types = [c["type"] for c in extracted["proposal"]["proposed"]]
    assert {"no_fly_zone", "battery_reserve", "sequencing", "return_to_base"} <= set(types)
    assert extracted["llm_attempts"][0]["ok"]

    # operator edits: raise the battery reserve to 25%, then confirms
    contracts = [dict(c, min_percent=25, name="battery_reserve(25%)") if c["type"] == "battery_reserve" else c
                 for c in extracted["proposal"]["proposed"]]
    edited = ok(client.put(f"/missions/{mid}/contracts", json={"contracts": contracts}))
    assert not edited["contracts_confirmed"]
    confirmed = ok(client.post(f"/missions/{mid}/contracts/confirm"))
    assert confirmed["contracts_confirmed"] and confirmed["confirmed_contracts_hash"] == confirmed["contracts_hash"]

    planned = ok(client.post(f"/missions/{mid}/plan"))
    assert planned["plan"]["version"] == 1 and planned["plan"]["source"] == "llm"

    verified = ok(client.post(f"/missions/{mid}/verify"))
    assert not verified["passed"] and verified["violations"] and verified["unsafe_steps"] == [2]
    cex = verified["violations"][0]
    assert {"contract_name", "step_index", "state", "reason"} <= set(cex) and verified["trace"][0]["index"] == 0

    repaired = ok(client.post(f"/missions/{mid}/repair"))
    assert repaired["status"] == "accepted" and repaired["original_version"] == 1 and repaired["final_version"] == 2
    assert repaired["final_verification"]["passed"] and repaired["attempts"][0]["method"] == "search"
    assert repaired["metrics"]["preservation_lcs"] == 1.0  # only inserted a detour waypoint

    plans = ok(client.get(f"/missions/{mid}/plans"))
    assert [p["version"] for p in plans["plans"]] == [1, 2] and plans["plans"][1]["source"] == "repair"
    assert ok(client.post(f"/missions/{mid}/verify", json={"plan_version": 2}))["passed"]
    assert ok(client.get(f"/missions/{mid}"))["status"] == "verified"

    started = ok(client.post(f"/missions/{mid}/execute",
                             json={"scenario_id": "obstacle_on_route", "seed": 3, "tick_delay_ms": 0}), 202)
    assert started["status"] == "running" and started["websocket_url"] == f"/ws/runs/{started['run_id']}"
    msgs = watch(client, started["run_id"])
    assert msgs[-1]["type"] == "outcome" and msgs[-1]["outcome"] == "completed"

    run = ok(client.get(f"/runs/{started['run_id']}"))
    assert run["status"] == "finished" and run["seed"] == 3
    result = run["result"]
    assert result["metrics"]["outcome"] == "completed" and result["metrics"]["checkpoints_done"] == ["C1", "C2"]
    assert result["detections"] and result["repairs"][0]["status"] == "accepted"
    assert result["actual_violations"] == [] and result["operator_review_needed"] is False
    assert result["path"][0] == [0, 0] and result["path"][-1] == [0, 0]
    assert ok(client.get(f"/missions/{mid}"))["status"] == "completed"
    assert [r["run_id"] for r in ok(client.get(f"/missions/{mid}/runs"))] == [started["run_id"]]


def test_finished_run_is_replayed_over_websocket(client):
    mid = ready_mission(client)
    run_id = ok(client.post(f"/missions/{mid}/execute", json={"tick_delay_ms": 0}), 202)["run_id"]
    first = watch(client, run_id)
    assert first[-1]["outcome"] == "completed"
    assert watch(client, run_id) == first  # replay is identical, from seq 0
    assert [m["seq"] for m in first] == list(range(len(first)))


# ----------------------------------------------------------------------------- confirmation (409)


def test_plan_and_verify_before_confirmation_are_409(client):
    mid = ok(client.post("/missions", json={"map_id": "small_field", "instruction": INSTRUCTION}), 201)["id"]
    err(client.post(f"/missions/{mid}/plan"), 409, "contracts_not_confirmed")
    ok(client.post(f"/missions/{mid}/contracts/extract"))
    err(client.post(f"/missions/{mid}/plan"), 409, "contracts_not_confirmed")
    err(client.post(f"/missions/{mid}/verify"), 409, "contracts_not_confirmed")
    err(client.post(f"/missions/{mid}/repair"), 409, "contracts_not_confirmed")
    err(client.post(f"/missions/{mid}/execute"), 409, "contracts_not_confirmed")


def test_editing_after_confirmation_is_409_until_confirmed_again(client):
    mid = ready_mission(client)
    contracts = ok(client.get(f"/missions/{mid}"))["contracts"]
    edited = ok(client.put(f"/missions/{mid}/contracts", json={"contracts": contracts[:-1]}))  # drop return_to_base
    assert not edited["contracts_confirmed"] and edited["status"] == "draft"
    for call in (lambda: client.post(f"/missions/{mid}/plan"),
                 lambda: client.post(f"/missions/{mid}/verify"),
                 lambda: client.post(f"/missions/{mid}/repair"),
                 lambda: client.post(f"/missions/{mid}/execute")):
        body = err(call(), 409, "contracts_changed")
        assert "confirmed again" in body["message"]
    ok(client.post(f"/missions/{mid}/contracts/confirm"))
    assert ok(client.post(f"/missions/{mid}/verify"))["plan_version"] == 2


def test_execute_needs_a_verified_plan(client):
    mid = ok(client.post("/missions", json={"map_id": "small_field", "instruction": INSTRUCTION}), 201)["id"]
    ok(client.post(f"/missions/{mid}/contracts/extract"))
    ok(client.post(f"/missions/{mid}/contracts/confirm"))
    err(client.post(f"/missions/{mid}/execute"), 409, "plan_not_ready")  # no plan
    ok(client.post(f"/missions/{mid}/plan"))
    body = err(client.post(f"/missions/{mid}/execute"), 409, "plan_not_ready")  # plan fails verification
    assert "repair it" in body["message"]


# ----------------------------------------------------------------------------- 404 / 422 / 502


def test_unknown_ids_are_404(client):
    err(client.get("/missions/nope"), 404, "mission_not_found")
    err(client.post("/missions/nope/plan"), 404, "mission_not_found")
    err(client.get("/missions/nope/plans"), 404, "mission_not_found")
    err(client.get("/maps/nope"), 404, "map_not_found")
    err(client.get("/maps/..%2F..%2Fconfigs%2Fllm"), 404)  # never a file path
    err(client.post("/missions", json={"map_id": "nope", "instruction": "x"}), 404, "map_not_found")
    err(client.get("/runs/nope"), 404, "run_not_found")
    err(client.get("/no/such/route"), 404, "not_found")
    mid = ready_mission(client)
    err(client.post(f"/missions/{mid}/execute", json={"scenario_id": "nope"}), 404, "scenario_not_found")
    err(client.post(f"/missions/{mid}/verify", json={"plan_version": 9}), 404, "plan_not_found")
    with client.websocket_connect("/ws/runs/nope") as ws:
        assert ws.receive_json()["error"] == "run_not_found"
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 4404


def test_bad_input_is_422(client):
    body = err(client.post("/missions", json={"map_id": "small_field"}), 422, "invalid_request")
    assert body["details"]["errors"][0]["loc"] == ["body", "instruction"]
    err(client.post("/missions", json={"map_id": "small_field", "instruction": "x", "surprise": 1}), 422, "invalid_request")
    mid = ready_mission(client)
    err(client.put(f"/missions/{mid}/contracts", json={"contracts": [{"type": "no_fly_zone", "zones": ["NOPE"]}]}),
        422, "invalid_input")
    err(client.put(f"/missions/{mid}/contracts", json={"contracts": [{"type": "teleport"}]}), 422, "invalid_request")
    dupes = err(client.put(f"/missions/{mid}/contracts", json={"contracts": [{"type": "return_to_base"}] * 2}),
                422, "invalid_input")
    assert "duplicate contract names" in dupes["message"]
    err(client.post(f"/missions/{mid}/execute", json={"tick_delay_ms": -1}), 422, "invalid_request")
    err(client.post(f"/missions/{mid}/execute", json={"tick_delay_ms": 999999}), 422, "invalid_input")
    other = ready_mission(client, "corridor", "Inspect every checkpoint and come back.")
    err(client.post(f"/missions/{other}/execute", json={"scenario_id": "obstacle_on_route"}), 422, "invalid_input")


def test_llm_failure_after_retries_is_502_with_attempt_history(tmp_path):
    bad = FakeLLM(["not json", "{still not", '{"contracts": [{"type": "teleport"}]}'])  # 1 call + 2 retries
    with TestClient(create_app(make_settings(tmp_path), provider=bad)) as client:
        mid = ok(client.post("/missions", json={"map_id": "small_field", "instruction": INSTRUCTION}), 201)["id"]
        body = err(client.post(f"/missions/{mid}/contracts/extract"), 502, "llm_failed")
        attempts = body["details"]["attempts"]
        assert [a["attempt"] for a in attempts] == [1, 2, 3] and not any(a["ok"] for a in attempts)
        assert attempts[0]["raw_text"] == "not json" and attempts[0]["error_kind"] == "json"
        assert "user_prompt" not in attempts[0]
        assert ok(client.get(f"/missions/{mid}"))["contracts"] == []  # nothing half-stored


# ----------------------------------------------------------------------------- WebSocket runs


def test_websocket_obstacle_run_messages_arrive_in_a_valid_order(client):
    mid = ready_mission(client)
    run_id = ok(client.post(f"/missions/{mid}/execute",
                            json={"scenario_id": "obstacle_on_route", "tick_delay_ms": 1}), 202)["run_id"]
    msgs = watch(client, run_id)
    types = [m["type"] for m in msgs]
    assert all(m["run_id"] == run_id for m in msgs)
    assert [m["seq"] for m in msgs] == list(range(len(msgs)))
    i_event, i_det, i_rep = types.index("event"), types.index("detection"), types.index("repair_result")
    assert types[:i_event] == ["state"] * i_event and i_event == 5  # ticks 0..4, then the event at tick 4
    assert i_event < i_det < types.index("repair_started") < i_rep
    assert set(types[i_rep + 1:-1]) == {"state"} and len(types[i_rep + 1:-1]) > 10
    assert types[-1] == "outcome" and msgs[-1]["outcome"] == "completed"
    assert msgs[i_event]["event"] == {"type": "obstacle_appears", "tick": 4, "cell": [3, 6], "id": None}
    assert msgs[i_det]["detection"]["detection_lead_ticks"] > 0
    assert msgs[i_rep]["repair"]["status"] == "accepted"
    ticks = [m["tick"] for m in msgs if m["type"] == "state"]
    assert ticks == list(range(len(ticks)))
    assert msgs[-1]["metrics"]["actual_violations"] == 0


def test_skipped_checkpoint_run_shows_contract_adaptation_and_review_flag(client):
    mid = ready_mission(client)
    before = ok(client.get(f"/missions/{mid}"))
    run_id = ok(client.post(f"/missions/{mid}/execute",
                            json={"scenario_id": "zone_closes_over_checkpoint", "tick_delay_ms": 0}), 202)["run_id"]
    msgs = watch(client, run_id)
    types = [m["type"] for m in msgs]
    assert "contract_adapted" in types and "checkpoint_skipped" in types
    skipped = next(m for m in msgs if m["type"] == "checkpoint_skipped")["checkpoint"]
    assert skipped["id"] == "C2" and "Z2" in skipped["reason"]
    assert msgs[-1]["outcome"] == "partial" and msgs[-1]["operator_review_needed"] is True

    result = ok(client.get(f"/runs/{run_id}"))["result"]
    assert result["operator_review_needed"] is True and result["metrics"]["operator_review_needed"] is True
    changes = {(a["contract_name"], a["change"]) for a in result["contract_adaptations"]}
    assert ("no_fly_zone", "modified") in changes and any(n.startswith("coverage") for n, _ in changes)
    # the confirmed contracts and their hash are untouched
    after = ok(client.get(f"/missions/{mid}"))
    assert after["contracts"] == before["contracts"] and after["contracts_confirmed"]
    assert after["confirmed_contracts_hash"] == before["confirmed_contracts_hash"]


# ----------------------------------------------------------------------------- config, CORS, spec


def test_fake_mode_and_cors_come_from_env(tmp_path):
    env = {"LLM_PROVIDER": "fake", "FRONTEND_ORIGIN": "http://localhost:5173, http://example.test",
           "DATABASE_URL": f"sqlite:///{(tmp_path / 'x.db').as_posix()}", "SIM_TICK_DELAY_MS": "0"}
    settings = load_settings(env=env)
    assert settings.fake_mode and settings.api.cors_origins == ["http://localhost:5173", "http://example.test"]
    assert settings.simulator.default_tick_delay_ms == 0
    settings.llm.log_dir = None
    settings.repair.record_path = None  # keep test runs out of data/repair_logs
    with TestClient(create_app(settings)) as client:
        r = client.options("/health", headers={"Origin": "http://localhost:5173", "Access-Control-Request-Method": "GET"})
        assert r.headers["access-control-allow-origin"] == "http://localhost:5173"
        r = client.get("/health", headers={"Origin": "http://evil.test"})
        assert "access-control-allow-origin" not in r.headers
        # the whole flow works with the built-in canned replies: no Ollama, no API key
        mid = ready_mission(client, "urban_block", "Inspect all checkpoints, keep 25% battery.")
        run_id = ok(client.post(f"/missions/{mid}/execute", json={"tick_delay_ms": 0}), 202)["run_id"]
        assert watch(client, run_id)[-1]["outcome"] == "completed"


def test_openapi_export_is_up_to_date(client):
    """docs/openapi.json is generated from api/schemas.py; re-export with: python -m api.main --export-openapi"""
    spec = client.get("/openapi.json").json()
    assert json.loads(OPENAPI_PATH.read_text(encoding="utf-8")) == spec
    assert "WSMessage" in spec["components"]["schemas"] and "ErrorResponse" in spec["components"]["schemas"]
    assert OPENAPI_PATH == BACKEND_DIR / "docs" / "openapi.json"


def test_api_keeps_the_missions_drone_not_the_scenarios(client):
    mid = ready_mission(client)  # default drone: capacity 100
    run_id = ok(client.post(f"/missions/{mid}/execute",
                            json={"scenario_id": "battery_drain_increase", "tick_delay_ms": 0}), 202)["run_id"]
    watch(client, run_id)
    result = ok(client.get(f"/runs/{run_id}"))["result"]
    assert result["metrics"]["battery_start"] == 100  # the scenario's capacity-50 drone is not used here
    assert result["repair_triggered"] == result["metrics"]["repair_triggered"]
