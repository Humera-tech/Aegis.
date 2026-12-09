"""Database operations. Routes never touch SQL directly; they load and save core models here."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from aegis.core.mission import Mission
from aegis.core.plan import Plan
from aegis.verifier.result import VerificationResult
from api.db.models import MissionRow, PlanVersionRow, RunMessageRow, RunRow, VerificationRow
from api.errors import not_found


class MissionRepository:
    def __init__(self, session: Session):
        self.s = session

    def row(self, mission_id: str) -> MissionRow:
        row = self.s.get(MissionRow, mission_id)
        if row is None:
            raise not_found("mission", mission_id)
        return row

    def plan_rows(self, mission_id: str) -> list[PlanVersionRow]:
        q = select(PlanVersionRow).where(PlanVersionRow.mission_id == mission_id).order_by(PlanVersionRow.version)
        return list(self.s.scalars(q))

    def get(self, mission_id: str) -> Mission:
        row = self.row(mission_id)
        plans = [Plan(actions=p.actions, version=p.version, source=p.source, parent_version=p.parent_version)
                 for p in self.plan_rows(mission_id)]
        return Mission.model_validate({**row.data, "plans": [p.model_dump(mode="json") for p in plans]})

    def list(self) -> list[MissionRow]:
        return list(self.s.scalars(select(MissionRow).order_by(MissionRow.created_at.desc())))

    def save(self, mission: Mission) -> MissionRow:
        """Insert or update the mission; store plan versions that are not stored yet (append-only)."""
        data = mission.model_dump(mode="json", exclude={"plans"})
        row = self.s.get(MissionRow, mission.id)
        if row is None:
            row = MissionRow(id=mission.id, map_id=mission.map_name or mission.grid.name,
                             instruction=mission.instruction, status=mission.status.value, data=data)
            self.s.add(row)
        else:
            row.status, row.data, row.instruction = mission.status.value, data, mission.instruction
            row.updated_at = datetime.now(timezone.utc)
        stored = {p.version for p in self.plan_rows(mission.id)} if row in self.s else set()
        for plan in mission.plans:
            if plan.version not in stored:
                self.s.add(PlanVersionRow(mission_id=mission.id, version=plan.version, source=plan.source.value,
                                          parent_version=plan.parent_version,
                                          actions=[a.model_dump(mode="json") for a in plan.actions]))
        self.s.flush()
        return row

    def add_verification(self, mission_id: str, plan_version: int, result: VerificationResult) -> None:
        self.s.add(VerificationRow(mission_id=mission_id, plan_version=plan_version, passed=result.passed,
                                   counterexamples=[v.model_dump(mode="json", exclude={"trace_prefix"})
                                                    for v in result.violations]))


class RunRepository:
    def __init__(self, session: Session):
        self.s = session

    def get(self, run_id: str) -> RunRow:
        row = self.s.get(RunRow, run_id)
        if row is None:
            raise not_found("run", run_id)
        return row

    def create(self, run_id: str, mission_id: str, scenario_id: str | None, seed: int, tick_delay_ms: int) -> RunRow:
        row = RunRow(id=run_id, mission_id=mission_id, scenario_id=scenario_id, seed=seed,
                     tick_delay_ms=tick_delay_ms, status="running")
        self.s.add(row)
        self.s.flush()
        return row

    def finish(self, run_id: str, status: str, result: dict | None, error: str | None, messages: list[dict]) -> None:
        row = self.get(run_id)
        row.status, row.result, row.error = status, result, error
        row.finished_at = datetime.now(timezone.utc)
        for m in messages:
            self.s.add(RunMessageRow(run_id=run_id, seq=m["seq"], type=m["type"], payload=m))

    def messages(self, run_id: str) -> list[dict]:
        q = select(RunMessageRow).where(RunMessageRow.run_id == run_id).order_by(RunMessageRow.seq)
        return [r.payload for r in self.s.scalars(q)]

    def for_mission(self, mission_id: str) -> list[RunRow]:
        q = select(RunRow).where(RunRow.mission_id == mission_id).order_by(RunRow.created_at)
        return list(self.s.scalars(q))
