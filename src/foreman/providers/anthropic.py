"""Live provider: Anthropic models through langchain-anthropic.

Every role uses structured output (`method="json_schema"`) with
`include_raw=True`, so the parsed Pydantic object and the real token usage
come back from the same call.
"""

from __future__ import annotations

import os

from .. import prompts
from ..llm import Meter, TransientLLMError
from ..models import Coverage, LLMReview, Plan, WorkerOutput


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

    def _structured(self, role: str, schema, prompt: str):
        with self.meter.measure(role) as m:
            try:
                res = self._chat.with_structured_output(schema, method="json_schema", include_raw=True).invoke(prompt)
            except Exception as e:  # pragma: no cover - network dependent
                if _is_transient(e):
                    raise TransientLLMError(str(e)) from e
                raise
            usage = getattr(res["raw"], "usage_metadata", None) or {}
            m.tokens(usage.get("input_tokens", 0), usage.get("output_tokens", 0))
            if res.get("parsing_error"):
                raise ValueError(f"{role} returned output that does not match {schema.__name__}")
            return res["parsed"]

    def plan(self, task, existing, missing):
        return self._structured(
            "planner", Plan, prompts.PLANNER.format(task=task, extra=prompts.replan_extra(existing, missing))
        )

    def work(self, task, subtask, feedback):
        return self._structured(
            "worker",
            WorkerOutput,
            prompts.WORKER.format(
                task=task,
                title=subtask.title,
                instructions=subtask.instructions,
                feedback=prompts.worker_feedback(feedback),
            ),
        )

    def review(self, task, subtask, output):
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

    def coverage(self, task, plan, results):
        return self._structured(
            "coverage", Coverage, prompts.COVERAGE.format(task=task, titles=", ".join(s.title for s in plan))
        )

    def synthesize(self, task, plan, results, gaps):  # pragma: no cover - network dependent
        body = "\n".join(
            f"- {s.title}: {results[s.id].output.model_dump_json()}"
            for s in plan
            if s.id in results and results[s.id].status == "ok" and s.title not in gaps
        )
        with self.meter.measure("synthesizer") as m:
            try:
                msg = self._chat.invoke(prompts.SYNTH.format(task=task, results=body, gaps=", ".join(gaps) or "none"))
            except Exception as e:
                if _is_transient(e):
                    raise TransientLLMError(str(e)) from e
                raise
            usage = msg.usage_metadata or {}
            m.tokens(usage.get("input_tokens", 0), usage.get("output_tokens", 0))
        return msg.content if isinstance(msg.content, str) else str(msg.content)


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
