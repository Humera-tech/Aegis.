"""Built-in canned replies for fake mode (LLM_PROVIDER=fake): no Ollama, no API key, no network.

`canned_reply(system, user)` answers the three prompts AEGIS sends, by reading the facts the
prompt itself states (checkpoint ids and cells, base, zone ids, the instruction, the rules, the
repair goals). It is deterministic and works for every map in missions/maps:

- contract extraction -> obstacle_avoidance, no_fly_zone (all zones), battery_reserve (the
  instruction's "NN%" or 20), waypoint_coverage (checkpoints the instruction names, else all),
  sequencing (if the instruction names 2+ checkpoints with an order word such as "then"),
  return_to_base.
- planning -> deliberately naive: straight lines checkpoint to checkpoint, then home. On the
  sample maps such a plan usually clips an obstacle or zone, so verify -> repair is visible.
- repair -> exactly the steps the repair task says the replacement must still achieve.

It only plays the LLM's role; the verifier still decides everything, as with a real model.
"""

from __future__ import annotations

import json
import re

from aegis.core.errors import LLMError

_ORDER_WORDS = re.compile(r"\b(then|before|after|first|followed by|in order|order)\b", re.IGNORECASE)
_CHECKPOINT_LINE = re.compile(r"^- (\S+) at \[(-?\d+), (-?\d+)\]\s*$", re.MULTILINE)
_BASE_LINE = re.compile(r"Base \(take-off and landing\): \[(-?\d+), (-?\d+)\]")
_PERCENT = re.compile(r"(\d{1,3})\s*%")
_STEP = re.compile(
    r"(inspect (?P<cp>\S+) at|move to|return to base at) \((?P<x>-?\d+),\s*(?P<y>-?\d+)\)"
)


def _section(text: str, start: str, end: str | None) -> str:
    i = text.find(start)
    if i < 0:
        return ""
    i += len(start)
    j = text.find(end, i) if end else -1
    return text[i:] if j < 0 else text[i:j]


def _checkpoints(user: str) -> dict[str, tuple[int, int]]:
    block = _section(user, "Checkpoints:", "Battery:")
    return {m.group(1): (int(m.group(2)), int(m.group(3))) for m in _CHECKPOINT_LINE.finditer(block)}


def _mentioned(text: str, ids) -> list[str]:
    """Checkpoint ids in the order they first appear in `text` (whole words only)."""
    found = []
    for m in re.finditer(r"[A-Za-z0-9_\-]+", text):
        if m.group(0) in ids and m.group(0) not in found:
            found.append(m.group(0))
    return found


def _extract(user: str) -> dict:
    instruction = _section(user, "# Instruction from the operator", "# Contract language").strip()
    checkpoints = _checkpoints(user)
    zones_block = _section(user, "Restricted zones (no-fly zones):", "Checkpoints:")
    has_zones = "- none" not in zones_block and zones_block.strip() != ""
    named = _mentioned(instruction, checkpoints)
    percent = _PERCENT.search(instruction)
    contracts: list[dict] = [{"type": "obstacle_avoidance"}]
    if has_zones:
        contracts.append({"type": "no_fly_zone"})
    contracts.append({"type": "battery_reserve", "min_percent": int(percent.group(1)) if percent else 20,
                      "require_return": True})
    if checkpoints:
        contracts.append({"type": "waypoint_coverage", "checkpoints": named or list(checkpoints)})
    if len(named) >= 2 and _ORDER_WORDS.search(instruction):
        contracts.append({"type": "sequencing", "order": named})
    contracts.append({"type": "return_to_base"})
    return {"contracts": contracts}


def _plan(user: str) -> dict:
    checkpoints = _checkpoints(user)
    base = _BASE_LINE.search(user)
    bx, by = (int(base.group(1)), int(base.group(2))) if base else (0, 0)
    instruction = _section(user, "# Mission", "# Rules the plan must satisfy")
    rules = _section(user, "# Rules the plan must satisfy", "# Output format")
    order: list[str] = []
    seq = re.search(r"in the order ([^.\n]+)", rules)
    if seq:
        order = [c.strip() for c in seq.group(1).split("->") if c.strip() in checkpoints]
    cov = re.search(r"inspects checkpoints ([^.\n]+)", rules)
    wanted = [c.strip() for c in cov.group(1).split(",") if c.strip() in checkpoints] if cov else []
    wanted = wanted or _mentioned(instruction, checkpoints) or list(checkpoints)
    targets = order + [c for c in wanted if c not in order]
    actions = [{"type": "inspect", "waypoint": list(checkpoints[c]), "target": c} for c in targets]
    actions.append({"type": "return_to_base", "waypoint": [bx, by]})
    return {"actions": actions, "notes": "canned fake-mode plan: straight lines, not checked"}


def _repair(user: str) -> dict:
    task = _section(user, "# Your task", None)
    goals = re.search(r"must still achieve, in a valid order: (.+?)\.\s*$", task, re.MULTILINE)
    actions = []
    for m in _STEP.finditer(goals.group(1) if goals else ""):
        wp = [int(m.group("x")), int(m.group("y"))]
        if m.group("cp"):
            actions.append({"type": "inspect", "waypoint": wp, "target": m.group("cp")})
        elif m.group(1).startswith("return"):
            actions.append({"type": "return_to_base", "waypoint": wp})
        else:
            actions.append({"type": "move", "waypoint": wp})
    return {"actions": actions}


def canned_reply(system: str, user: str) -> str:
    """The canned answer to one AEGIS prompt, as JSON text."""
    if "translate a drone operator's mission instruction" in system:
        return json.dumps(_extract(user))
    if "You repair one broken part" in system:
        return json.dumps(_repair(user))
    if "mission planner" in system:
        return json.dumps(_plan(user))
    raise LLMError("fake mode: no canned reply for this prompt (unknown task)")
