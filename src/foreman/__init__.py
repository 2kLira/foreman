"""foreman: a planner, parallel workers and a judge, wired with LangGraph."""

from .graph import PipelineConfig, build_graph, make_checkpointer, run, worst_case_calls
from .llm import LLM, Meter, TransientLLMError, Usage
from .models import HumanDecision
from .providers.scripted import ProcessCrash, RandomFaultLLM, ScriptedLLM
from .runner import Execution


def __getattr__(name: str) -> type:
    # imported lazily so the offline path never needs langchain-anthropic
    if name == "AnthropicLLM":
        from .providers.anthropic import AnthropicLLM

        return AnthropicLLM
    raise AttributeError(name)


__all__ = [
    "AnthropicLLM",
    "Execution",
    "HumanDecision",
    "LLM",
    "Meter",
    "PipelineConfig",
    "ProcessCrash",
    "RandomFaultLLM",
    "ScriptedLLM",
    "TransientLLMError",
    "Usage",
    "build_graph",
    "make_checkpointer",
    "run",
    "worst_case_calls",
]
__version__ = "0.3.0"
