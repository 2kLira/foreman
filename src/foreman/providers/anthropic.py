"""Live provider: Anthropic models through langchain-anthropic.

Every role uses structured output (`method="json_schema"`) with
`include_raw=True`, so the parsed Pydantic object and the real token usage
come back from the same call.
"""

from __future__ import annotations

import os
from typing import TypeVar

from pydantic import BaseModel

from .. import prompts
from ..llm import Meter, TransientLLMError
from ..models import Coverage, LLMReview, Plan, Subtask, WorkerOutput, WorkerResult

M = TypeVar("M", bound=BaseModel)


class AnthropicLLM:
    """Requires `pip install -e '.[anthropic]'` and ANTHROPIC_API_KEY."""

    def __init__(self, model: str | None = None, meter: Meter | None = None) -> None:
        try:
            from langchain_anthropic import ChatAnthropic
        except ImportError as e:  # pragma: no cover
            raise SystemExit("Live mode needs the extra: pip install -e '.[anthropic]'") from e
        self.model = model or os.getenv("FOREMAN_MODEL", "claude-sonnet-5-5")
        # retries are the pipeline's job, not the SDK's, so failures are visible in the trace
        self._chat = ChatAnthropic(model=self.model, max_retries=0, timeout=60)
        self.meter = meter or Meter()

    def _structured(self, role: str, schema: type[M], prompt: str) -> M:
        with self.meter.measure(role) as m:
            try:
                res = self._chat.with_structured_output(schema, method="json_schema", include_raw=True).invoke(prompt)
            except Exception as e:  # pragma: no cover - network dependent
                if _is_transient(e):
                    raise TransientLLMError(str(e), retry_after=_retry_after(e)) from e
                raise
            usage = getattr(res["raw"], "usage_metadata", None) or {}
            m.tokens(usage.get("input_tokens", 0), usage.get("output_tokens", 0))
            if res.get("parsing_error"):
                raise ValueError(f"{role} returned output that does not match {schema.__name__}")
            parsed = res["parsed"]
            assert isinstance(parsed, schema)
            return parsed

    def plan(self, task: str, existing: list[Subtask], missing: list[str]) -> Plan:
        return self._structured(
            "planner", Plan, prompts.PLANNER.format(task=task, extra=prompts.replan_extra(existing, missing))
        )

    def work(self, task: str, subtask: Subtask, feedback: str | None, context: str | None = None) -> WorkerOutput:
        return self._structured(
            "worker",
            WorkerOutput,
            prompts.WORKER.format(
                task=task,
                title=subtask.title,
                instructions=subtask.instructions,
                context=prompts.worker_context(context),
                feedback=prompts.worker_feedback(feedback),
            ),
        )

    def review(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview:
        return self._structured(
            "judge",
            LLMReview,
            prompts.JUDGE.format(
                task=task,
                title=subtask.title,
                instructions=subtask.instructions,
                answer=output.model_dump_json(),
            ),
        )

    def audit(self, task: str, subtask: Subtask, output: WorkerOutput) -> LLMReview:
        return self._structured(
            "audit",
            LLMReview,
            prompts.AUDIT.format(
                task=task, title=subtask.title, instructions=subtask.instructions, answer=output.model_dump_json()
            ),
        )

    def coverage(self, task: str, plan: list[Subtask], results: dict[str, WorkerResult]) -> Coverage:
        return self._structured(
            "coverage", Coverage, prompts.COVERAGE.format(task=task, titles=", ".join(s.title for s in plan))
        )

    def synthesize(  # pragma: no cover - network dependent
        self, task: str, plan: list[Subtask], results: dict[str, WorkerResult], gaps: list[str]
    ) -> str:
        accepted = [(s.title, r.output) for s in plan if (r := results.get(s.id)) and r.output and s.title not in gaps]
        body = "\n".join(f"- {title}: {out.model_dump_json()}" for title, out in accepted)
        with self.meter.measure("synthesizer") as m:
            try:
                msg = self._chat.invoke(prompts.SYNTH.format(task=task, results=body, gaps=", ".join(gaps) or "none"))
            except Exception as e:
                if _is_transient(e):
                    raise TransientLLMError(str(e), retry_after=_retry_after(e)) from e
                raise
            usage = msg.usage_metadata or {}
            m.tokens(usage.get("input_tokens", 0), usage.get("output_tokens", 0))
        content = msg.content
        return content if isinstance(content, str) else str(content)


def _retry_after(e: Exception) -> float | None:  # pragma: no cover - network dependent
    """Read the provider's Retry-After hint from a 429 or 529, if it sent one."""
    headers = getattr(getattr(e, "response", None), "headers", None) or {}
    raw = headers.get("retry-after")
    try:
        return float(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _is_transient(e: Exception) -> bool:  # pragma: no cover
    try:
        import anthropic

        return isinstance(
            e,
            (
                anthropic.RateLimitError,
                anthropic.APITimeoutError,
                anthropic.APIConnectionError,
                anthropic.InternalServerError,
            ),
        )
    except ImportError:
        return False
