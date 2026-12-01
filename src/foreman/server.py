"""HTTP service: start runs, stream their events, answer human reviews.

    POST /runs                      start a run (offline scenario or live task)
    GET  /runs/{id}                 status, verdict, answer, pending question, usage
    GET  /runs/{id}/events?after=n  Server-Sent Events: replay from n, then live until done or paused
    POST /runs/{id}/decision        answer a paused human review, the run continues
    POST /runs/{id}/cancel          stop cooperatively, ship what is verified
    GET  /healthz
    GET  /                          a small live viewer

Runs execute on background threads and live in this process. The
checkpointer is pluggable, so moving to several processes means swapping in
a shared saver (SQLite here, Postgres in production) and a shared run index.

    pip install -e ".[server]" && foreman serve
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from pydantic import BaseModel, Field

from .graph import PipelineConfig
from .llm import LLM
from .models import HumanDecision
from .runner import Execution
from .scenarios import SCENARIOS, TASK
from .state import Event, PipelineState

Status = Literal["running", "paused", "done", "failed"]


class RunRequest(BaseModel):
    scenario: str | None = Field(None, description="Offline scenario name. No API key needed.")
    task: str | None = Field(None, description="Task for a live run (needs ANTHROPIC_API_KEY).")
    human_review: bool | None = None
    max_rounds: int | None = Field(None, ge=1, le=10)
    max_model_calls: int | None = Field(None, ge=1)
    latency_scale: float = Field(1.0, ge=0, le=5, description="Simulated latency for offline runs.")


class RunView(BaseModel):
    id: str
    status: Status
    task: str
    verdict: str | None = None
    final: str | None = None
    gaps: list[str] = []
    stop_reason: str | None = None
    question: dict[str, Any] | None = None
    events: int = 0
    usage: dict[str, dict[str, float]] = {}
    error: str | None = None


@dataclass
class Run:
    id: str
    task: str
    llm: LLM
    execution: Execution
    status: Status = "running"
    events: list[Event] = field(default_factory=list)
    state: PipelineState | None = None
    error: str | None = None
    cond: threading.Condition = field(default_factory=threading.Condition)

    def push(self, e: Event) -> None:
        with self.cond:
            self.events.append(e)
            self.cond.notify_all()

    def settle(self, status: Status, state: PipelineState | None = None, error: str | None = None) -> None:
        with self.cond:
            self.status, self.state, self.error = status, state, error
            self.cond.notify_all()

    def view(self) -> RunView:
        s = self.state or {}
        return RunView(
            id=self.id,
            status=self.status,
            task=self.task,
            verdict=s.get("verdict") if self.status == "done" else None,
            final=s.get("final"),
            gaps=s.get("gaps", []) if self.status == "done" else [],
            stop_reason=s.get("stop_reason"),
            question=self.execution.interrupt if self.status == "paused" else None,
            events=len(self.events),
            usage={role: u.__dict__ for role, u in self.llm.meter.by_role().items() if u.calls},
            error=self.error,
        )


def create_app() -> FastAPI:
    app = FastAPI(title="foreman", version="0.4.0", description="Planner, parallel workers and a judge.")
    runs: dict[str, Run] = {}

    def drive(run: Run, step: Any) -> None:
        try:
            state = step()
            run.settle("paused" if run.execution.paused else "done", state)
        except Exception as e:  # noqa: BLE001  surfaced to the client, never kills the server
            run.settle("failed", error=f"{type(e).__name__}: {e}")

    def get(run_id: str) -> Run:
        if run_id not in runs:
            raise HTTPException(404, f"no run {run_id}")
        return runs[run_id]

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/scenarios")
    def scenarios() -> list[dict[str, str]]:
        return [{"name": s.name, "title": s.title, "story": s.story} for s in SCENARIOS.values()]

    @app.post("/runs", status_code=201)
    def create(req: RunRequest) -> RunView:
        if (req.scenario is None) == (req.task is None):
            raise HTTPException(422, "give exactly one of 'scenario' or 'task'")
        llm: LLM
        if req.scenario is not None:
            if req.scenario not in SCENARIOS:
                raise HTTPException(404, f"unknown scenario {req.scenario}")
            sc = SCENARIOS[req.scenario]
            llm, task, base = sc.llm(req.latency_scale), TASK, sc.config
            base = PipelineConfig(**{**base.__dict__, "backoff_base": 0.1 * max(req.latency_scale, 0.05)})
        else:
            from .providers.anthropic import AnthropicLLM

            llm, task, base = AnthropicLLM(), req.task or "", PipelineConfig(backoff_base=1.0)
        overrides = {
            k: v
            for k, v in {
                "human_review": req.human_review,
                "max_rounds": req.max_rounds,
                "max_model_calls": req.max_model_calls,
            }.items()
            if v is not None
        }
        cfg = PipelineConfig(**{**base.__dict__, **overrides})
        rid = uuid.uuid4().hex[:10]
        run = Run(rid, task, llm, Execution(llm, cfg, thread_id=rid))
        runs[rid] = run
        threading.Thread(target=drive, args=(run, lambda: run.execution.start(task, run.push)), daemon=True).start()
        return run.view()

    @app.get("/runs/{run_id}")
    def read(run_id: str) -> RunView:
        return get(run_id).view()

    @app.post("/runs/{run_id}/decision")
    def decide(run_id: str, decision: HumanDecision) -> RunView:
        run = get(run_id)
        with run.cond:
            if run.status != "paused":
                raise HTTPException(409, f"run is {run.status}, not waiting for a decision")
            run.status = "running"
        threading.Thread(
            target=drive, args=(run, lambda: run.execution.answer(decision, run.push)), daemon=True
        ).start()
        return run.view()

    @app.post("/runs/{run_id}/cancel")
    def cancel(run_id: str) -> RunView:
        """Cooperative: in flight calls finish, nothing new starts, the answer ships with what is verified."""
        run = get(run_id)
        with run.cond:
            status = run.status
            if status in ("done", "failed"):
                raise HTTPException(409, f"run is already {status}")
            run.execution.cancel()
            if status == "paused":
                run.status = "running"
        if status == "paused":
            note = HumanDecision(action="accept_partial", note="cancelled")
            threading.Thread(
                target=drive, args=(run, lambda: run.execution.answer(note, run.push)), daemon=True
            ).start()
        return run.view()

    @app.get("/runs/{run_id}/events")
    def events(run_id: str, after: int = 0) -> StreamingResponse:
        """Replays events from index `after`, then follows the run live."""
        run = get(run_id)

        def stream() -> Iterator[str]:
            sent = max(after, 0)
            while True:
                with run.cond:
                    if sent == len(run.events) and run.status == "running":
                        run.cond.wait(timeout=15)
                    batch, status = run.events[sent:], run.status
                for e in batch:
                    yield f"event: trace\ndata: {e.model_dump_json()}\n\n"
                sent += len(batch)
                if not batch and status != "running":
                    yield f"event: status\ndata: {json.dumps(run.view().model_dump())}\n\n"
                    return
                if not batch:
                    yield ": keepalive\n\n"

        return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})

    @app.get("/", response_class=HTMLResponse)
    def viewer() -> str:
        return (Path(__file__).parent / "viewer.html").read_text()

    app.state.runs = runs
    return app


def wait_until(app: FastAPI, run_id: str, statuses: set[str], timeout: float = 10) -> Run:
    """Test helper: block until a run reaches one of `statuses`."""
    run: Run = app.state.runs[run_id]
    deadline = time.time() + timeout
    with run.cond:
        while run.status not in statuses:
            left = deadline - time.time()
            if left <= 0:
                raise TimeoutError(f"run {run_id} still {run.status}")
            run.cond.wait(timeout=left)
    return run


app = create_app()
