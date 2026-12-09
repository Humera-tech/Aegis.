"""Validates contract files: every contract parses, and compiles against the map it is used with.

    python scripts/validate_contract_dsl.py                       # every mission and scenario file
    python scripts/validate_contract_dsl.py missions/hard         # a folder (recursively)
    python scripts/validate_contract_dsl.py my_contracts.json --map small_field
    python scripts/validate_contract_dsl.py ... --show            # also print each compiled formula

Understands three kinds of JSON file:
- a generated mission: `ground_truth_contracts` + `map` (missions/<tier>/*.json);
- a runtime scenario: `contracts` + `map`, by name or inline (missions/runtime_events, real_incidents);
- a bare contract set: a list of contracts or {"contracts": [...]}. Compiling needs a map, so pass
  --map; without one only the syntax is checked.
Map files (missions/maps) are skipped.

Checks, per file: the JSON parses; every contract matches the contract DSL schema
(aegis/contracts/templates.py: field names, types, ranges, no unknown fields); contract names are
unique; and each contract compiles to its LTLf formula on the map (aegis/contracts/compiler.py),
which catches references to zones or checkpoints the map does not have.
Exit status 0 if every file is valid, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from aegis.contracts.compiler import compile_contracts  # noqa: E402
from aegis.contracts.schema import parse_contracts  # noqa: E402
from aegis.core.errors import AegisError  # noqa: E402
from aegis.core.grid import Grid, load_map  # noqa: E402

DEFAULT_PATHS = [BACKEND / "missions"]


def _files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            out += sorted(f for f in p.rglob("*.json") if "maps" not in f.relative_to(p).parts and p.name != "maps")
        else:
            out.append(p)
    return out


def _split(data, map_override: str | None) -> tuple[str, object, Grid | None]:
    """(kind, contract data, map or None) for one file's JSON."""
    if isinstance(data, dict) and "ground_truth_contracts" in data:
        return "mission", data["ground_truth_contracts"], Grid.from_dict(data["map"])
    if isinstance(data, dict) and "plan" in data and "contracts" in data and "map" in data:
        m = data["map"]
        return "scenario", data["contracts"], Grid.from_dict(m) if isinstance(m, dict) else load_map(m)
    if isinstance(data, dict) and "width" in data and "obstacles" in data:
        return "map", None, None
    return "contracts", data, load_map(map_override) if map_override else None


def validate_file(path: Path, map_override: str | None = None, show: bool = False) -> tuple[bool, str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return False, f"cannot read JSON: {exc}"
    try:
        kind, raw, grid = _split(data, map_override)
        if kind == "map":
            return True, "map file (skipped)"
        contracts = parse_contracts(raw).contracts  # schema, types, unique names
        if grid is None:
            return True, f"{kind}: {len(contracts)} contract(s), syntax OK (no map given: not compiled)"
        compiled = compile_contracts(contracts, grid)
    except (AegisError, KeyError, TypeError, ValueError) as exc:
        return False, f"{type(exc).__name__}: {exc}"
    if show:
        for c in compiled:
            print(f"      {c.name}: {c.formula_text}")
    return True, f"{kind}: {len(compiled)} contract(s) compile on map {grid.name!r}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Validate contract files against the contract DSL.")
    ap.add_argument("paths", nargs="*", type=Path, help="files or folders (default: missions/)")
    ap.add_argument("--map", default=None, help="map name or path, for bare contract files")
    ap.add_argument("--show", action="store_true", help="print each compiled LTLf formula")
    args = ap.parse_args(argv)
    files = _files(args.paths or DEFAULT_PATHS)
    if not files:
        print("no JSON files found")
        return 1
    bad = 0
    for f in files:
        ok, msg = validate_file(f, args.map, args.show)
        bad += not ok
        try:
            name = f.resolve().relative_to(BACKEND)
        except ValueError:
            name = f
        if not ok or args.show or len(files) <= 20:
            print(f"{'OK   ' if ok else 'ERROR'} {name}: {msg}")
    print(f"{len(files) - bad}/{len(files)} file(s) valid")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
