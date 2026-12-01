"""The provider contract and usage metering.

The graph never talks to a vendor SDK directly. It talks to the `LLM`
protocol, which has one method per role. Implementations:

    foreman.providers.scripted.ScriptedLLM     offline, deterministic, injectable faults
    foreman.providers.scripted.RandomFaultLLM  offline, random faults for benchmarking
    foreman.providers.anthropic.AnthropicLLM   live, structured output via langchain-anthropic
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Protocol

from .models import Coverage, LLMReview, Plan, Subtask, WorkerOutput, WorkerResult

ROLES = ("planner", "worker", "judge", "audit", "coverage", "synthesizer")


class TransientLLMError(RuntimeError):
    """Timeouts, rate limits, 5xx. Worth retrying.

    `retry_after` carries the provider's own hint (the Retry-After header on a
    429) and overrides the computed backoff when it is longer.
    """

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLM(Protocol):
    meter: Meter

    def plan(self, task: str, existing: list[Subtask], missing: list[str]) -> Plan: ...

    def work(self, task: str, subtask: Subtask, feedback: str | None, context: str | None = None) -> WorkerOutput: ...

    def review(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview: ...

    def audit(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview:
        """Stricter second opinion, only called for narrow passes."""
        ...

    def coverage(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult]) -> Coverage: ...

    def synthesize(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult], gaps: list[str]) -> str: ...


@dataclass
class Usage:
    calls: int = 0
    failed: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0

    def __add__(self, o: Usage) -> Usage:
        return Usage(
            self.calls + o.calls,
            self.failed + o.failed,
            self.input_tokens + o.input_tokens,
            self.output_tokens + o.output_tokens,
            self.seconds + o.seconds,
        )


class _Call:
    def __init__(self) -> None:
        self.input_tokens = 0
        self.output_tokens = 0

    def tokens(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens, self.output_tokens = input_tokens, output_tokens


class Meter:
    """Thread safe per role accounting of calls, tokens and latency.

    Prices are USD per million tokens and default to placeholders; set
    FOREMAN_PRICE_IN and FOREMAN_PRICE_OUT to your model's real prices.
    """

    def __init__(self, price_in: float | None = None, price_out: float | None = None) -> None:
        self.price_in = price_in if price_in is not None else float(os.getenv("FOREMAN_PRICE_IN", "3"))
        self.price_out = price_out if price_out is not None else float(os.getenv("FOREMAN_PRICE_OUT", "15"))
        self._by_role: dict[str, Usage] = {r: Usage() for r in ROLES}
        self._lock = threading.Lock()

    @contextmanager
    def measure(self, role: str) -> Iterator[_Call]:
        call, start, ok = _Call(), time.perf_counter(), False
        try:
            yield call
            ok = True
        finally:
            u = Usage(1, 0 if ok else 1, call.input_tokens, call.output_tokens, time.perf_counter() - start)
            with self._lock:
                self._by_role[role] = self._by_role[role] + u

    def by_role(self) -> dict[str, Usage]:
        with self._lock:
            return dict(self._by_role)

    def total(self) -> Usage:
        t = Usage()
        for u in self.by_role().values():
            t = t + u
        return t

    def cost(self, u: Usage | None = None) -> float:
        u = u or self.total()
        return (u.input_tokens * self.price_in + u.output_tokens * self.price_out) / 1_000_000
