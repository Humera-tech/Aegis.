"""WebSocket: streams simulation runs. Also the run manager that executes runs in the background.

WS /ws/runs/{run_id}
    Sends every message of the run as JSON, in order, from the first (seq 0) on, then closes.
    Connect at any time: earlier messages are replayed first, so nothing is missed. A finished
    run (even from an earlier server session) is replayed from the database. The last message
    is always {"type": "outcome", ...}. Message schemas: api/schemas.py (WSMessage).
    Unknown run id: one ErrorResponse JSON ({"error": "run_not_found", ...}), then close code 4404.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import TypeAdapter

from aegis.pipeline.orchestrator import Orchestrator
from aegis.runtime.events import Scenario
from api.db.database import Database
from api.db.repositories import MissionRepository, RunRepository
from api.errors import ApiError, error_body
from api.schemas import WSMessage
from api.services import run_result

log = logging.getLogger("aegis.api.runs")
_MESSAGE = TypeAdapter(WSMessage)
POLL_S = 0.02
KEEP_FINISHED = 200  # finished runs kept in memory (all runs are in the database anyway)


class RunHandle:
    """Messages of one run, appended by the worker thread and read by any number of sockets."""

    def __init__(self, run_id: str, tick_delay_ms: int):
        self.run_id = run_id
        self.delay_s = tick_delay_ms / 1000.0
        self._messages: list[dict] = []
        self._lock = threading.Lock()
        self._seq = 0
        self._tick = 0
        self._outcome: dict | None = None
        self.done = threading.Event()

    def push(self, raw: dict) -> None:
        """Called by the monitor for every message. Each one is validated against its schema."""
        msg = _MESSAGE.validate_python({**raw, "run_id": self.run_id, "seq": self._seq}).model_dump(mode="json")
        self._seq += 1
        self._tick = msg["tick"]
        if msg["type"] == "outcome":
            self._outcome = msg  # released only after the result is saved (see publish_outcome)
            return
        with self._lock:
            self._messages.append(msg)
        if msg["type"] == "state" and self.delay_s:
            time.sleep(self.delay_s)

    def push_error(self, message: str) -> None:
        self.push({"type": "outcome", "tick": self._tick, "outcome": "error", "message": message,
                   "operator_review_needed": False, "metrics": None})

    def all_messages(self) -> list[dict]:
        with self._lock:
            return [*self._messages, *([self._outcome] if self._outcome else [])]

    def publish_outcome(self) -> None:
        with self._lock:
            if self._outcome is not None:
                self._messages.append(self._outcome)
        self.done.set()

    def since(self, index: int) -> list[dict]:
        with self._lock:
            return list(self._messages[index:])


class RunManager:
    def __init__(self, db: Database, orchestrator: Orchestrator):
        self.db = db
        self.orchestrator = orchestrator
        self._handles: dict[str, RunHandle] = {}
        self._lock = threading.Lock()

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex[:12]

    def get(self, run_id: str) -> RunHandle | None:
        with self._lock:
            return self._handles.get(run_id)

    def start(self, run_id: str, mission_id: str, scenario: Scenario | None, seed: int, tick_delay_ms: int) -> RunHandle:
        handle = RunHandle(run_id, tick_delay_ms)
        with self._lock:
            self._handles[run_id] = handle
            finished = [k for k, h in self._handles.items() if h.done.is_set()]
            for k in finished[: max(0, len(finished) - KEEP_FINISHED)]:
                del self._handles[k]
        threading.Thread(target=self._work, args=(handle, mission_id, scenario, seed),
                         name=f"run-{run_id}", daemon=True).start()
        return handle

    def _work(self, handle: RunHandle, mission_id: str, scenario: Scenario | None, seed: int) -> None:
        status, result, error, mission_status = "finished", None, None, None
        try:
            with self.db.session() as s:
                mission = MissionRepository(s).get(mission_id)
            run = self.orchestrator.execute(mission, scenario=scenario, seed=seed, on_message=handle.push)
            result = run_result(run, mission.grid.start_position).model_dump(mode="json")
            mission_status = mission.status
        except Exception as exc:  # the stream must still end with an outcome
            log.exception("run %s failed", handle.run_id)
            status, error = "failed", f"{type(exc).__name__}: {exc}"
            handle.push_error(error)
        try:
            with self.db.session() as s:
                RunRepository(s).finish(handle.run_id, status, result, error, handle.all_messages())
                if mission_status is not None:
                    repo = MissionRepository(s)
                    fresh = repo.get(mission_id)
                    fresh.status = mission_status
                    repo.save(fresh)
        except Exception:
            log.exception("could not save run %s", handle.run_id)
        finally:
            handle.publish_outcome()


router = APIRouter()


@router.websocket("/ws/runs/{run_id}")
async def run_stream(websocket: WebSocket, run_id: str) -> None:
    app = websocket.app.state.aegis
    await websocket.accept()
    try:
        handle = app.runs.get(run_id)
        if handle is None:  # not live in this server process: replay from the database
            try:
                with app.db.session() as s:
                    repo = RunRepository(s)
                    row = repo.get(run_id)
                    messages = repo.messages(run_id)
            except ApiError as exc:
                await websocket.send_json(error_body(exc.code, exc.message, exc.details))
                await websocket.close(code=4404)
                return
            if not messages or messages[-1]["type"] != "outcome":  # interrupted by a server restart
                messages.append(_MESSAGE.validate_python({
                    "type": "outcome", "run_id": run_id, "seq": len(messages), "tick": 0, "outcome": "error",
                    "message": f"run {row.id} did not finish (status {row.status}); the server stopped during it",
                    "operator_review_needed": False, "metrics": None}).model_dump(mode="json"))
            for m in messages:
                await websocket.send_json(m)
            await websocket.close()
            return

        sent = 0
        while True:
            batch = handle.since(sent)
            for m in batch:
                await websocket.send_json(m)
            sent += len(batch)
            if batch and batch[-1]["type"] == "outcome":
                break
            await asyncio.sleep(POLL_S)
        await websocket.close()
    except WebSocketDisconnect:
        return
