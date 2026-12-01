"""Streaming execution with checkpoints, crash resume and human decisions.

ex = Execution(llm, cfg)
state = ex.start(task, on_event=print, decide=ask_human)

# process died?  same thread id, new process, same checkpointer:
state = Execution(llm, cfg, checkpointer=saver, thread_id=tid).resume(on_event=print)
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from typing import Any, cast

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command

from .graph import PipelineConfig, build_graph, initial_state, make_checkpointer
from .llm import LLM
from .models import HumanDecision
from .state import Event, PipelineState

OnEvent = Callable[[Event], None]
Decide = Callable[[dict[str, Any]], HumanDecision]


class Execution:
    def __init__(
        self,
        llm: LLM,
        cfg: PipelineConfig | None = None,
        *,
        checkpointer: BaseCheckpointSaver[str] | None = None,
        thread_id: str | None = None,
    ) -> None:
        self.checkpointer = checkpointer or make_checkpointer()
        self.stop = threading.Event()
        self.graph = build_graph(llm, cfg, self.checkpointer, self.stop)
        self.thread_id = thread_id or uuid.uuid4().hex[:8]
        self.config: RunnableConfig = {"recursion_limit": 100, "configurable": {"thread_id": self.thread_id}}
        self.interrupt: dict[str, Any] | None = None

    def start(self, task: str, on_event: OnEvent | None = None, decide: Decide | None = None) -> PipelineState:
        return self._drive(initial_state(task), on_event, decide)

    def resume(self, on_event: OnEvent | None = None, decide: Decide | None = None) -> PipelineState:
        """Continue from the last checkpoint. Only unfinished work runs again."""
        return self._drive(None, on_event, decide, resumed_at=time.time())

    def answer(
        self, decision: HumanDecision, on_event: OnEvent | None = None, decide: Decide | None = None
    ) -> PipelineState:
        """Resume a run that is paused on a human review."""
        return self._drive(Command(resume=decision.model_dump()), on_event, decide)

    def cancel(self) -> None:
        """Cooperative cancel: no new attempts or rounds; the run ends with what is verified."""
        self.stop.set()

    @property
    def paused(self) -> bool:
        return self.interrupt is not None

    def state(self) -> PipelineState:
        return cast(PipelineState, self.graph.get_state(self.config).values)

    def _drive(
        self,
        inp: PipelineState | Command[Any] | None,
        on_event: OnEvent | None,
        decide: Decide | None,
        resumed_at: float | None = None,
    ) -> PipelineState:
        while True:
            self.interrupt = None
            for chunk in self.graph.stream(inp, self.config, stream_mode="updates"):
                for node, update in chunk.items():
                    if node == "__interrupt__":
                        self.interrupt = update[0].value
                    elif update and on_event:
                        for e in sorted(update.get("trace", []), key=lambda e: e.t):
                            if resumed_at and e.t < resumed_at:
                                # finished before the crash; LangGraph replays the saved write, no new call
                                e = e.model_copy(update={"detail": e.detail + " (restored from checkpoint)"})
                            on_event(e)
            if self.interrupt is None or decide is None:
                return self.state()
            inp = Command(resume=decide(self.interrupt).model_dump())
