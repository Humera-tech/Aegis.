"""scripts/smoke_test.py and scripts/validate_contract_dsl.py."""

import json

from scripts import smoke_test, validate_contract_dsl


def test_smoke_test_passes_every_stage(capsys):
    assert smoke_test.main() == 0
    out = capsys.readouterr().out
    assert "SMOKE TEST: PASS" in out and "FAIL " not in out


def test_contract_validator_accepts_the_repo_and_rejects_bad_files(tmp_path, capsys):
    assert validate_contract_dsl.main([]) == 0
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps([{"type": "no_fly_zone", "zones": ["NOPE"]}]), encoding="utf-8")
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps([{"type": "battery_reserve", "min_percent": 150}]), encoding="utf-8")
    good = tmp_path / "good.json"
    good.write_text(json.dumps({"contracts": [{"type": "sequencing", "order": ["C1", "C2"]}]}), encoding="utf-8")
    assert validate_contract_dsl.main([str(good), "--map", "small_field"]) == 0
    assert validate_contract_dsl.main([str(bad), "--map", "small_field"]) == 1   # unknown zone: compile error
    assert validate_contract_dsl.main([str(schema)]) == 1                         # out of range: schema error
    assert validate_contract_dsl.main([str(bad)]) == 0                            # no map: syntax only
    assert "unknown restricted zone" in capsys.readouterr().out
