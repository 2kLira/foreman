"""A small document corpus: retrieval for workers, verification for the judge.

Workers get the most relevant documents as context and must cite them with
exact quotes. The judge then checks every citation mechanically: the source
must exist and the quote must actually appear in it. A fabricated quote fails
no matter how plausible it sounds, which is the one hallucination an LLM
reviewer is worst at catching.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from pathlib import Path

from .models import Citation, WorkerOutput

_WORD = re.compile(r"[a-z0-9]+")
_STOP = {
    "the", "a", "an", "and", "or", "of", "to", "in", "for", "on", "at", "is", "are", "be", "by", "with",
    "that", "this", "it", "as", "from", "each", "about", "into", "than", "what", "which", "should",
}  # fmt: skip


def tokens(text: str) -> list[str]:
    return [w for w in _WORD.findall(text.lower()) if w not in _STOP and len(w) > 2]


def normalize(text: str) -> str:
    return " ".join(_WORD.findall(text.lower()))


def sentences(text: str) -> list[str]:
    body = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]
    out: list[str] = []
    for line in body:
        out += [s.strip() for s in re.split(r"(?<=[.!?])\s+", line) if s.strip()]
    return out


class Corpus:
    def __init__(self, docs: dict[str, str]) -> None:
        self.docs = docs
        self._tf = {d: Counter(tokens(t)) for d, t in docs.items()}
        df = Counter(w for tf in self._tf.values() for w in tf)
        n = len(docs)
        self._idf = {w: math.log(1 + n / c) for w, c in df.items()}
        self._norm = {d: normalize(t) for d, t in docs.items()}

    @classmethod
    def from_dir(cls, path: str | Path) -> Corpus:
        return cls({p.stem: p.read_text() for p in sorted(Path(path).glob("*.md"))})

    @classmethod
    def bundled(cls) -> Corpus:
        """The illustrative notes shipped with the demo scenarios."""
        return cls.from_dir(Path(__file__).parent / "corpus")

    def search(self, query: str, k: int = 2) -> list[tuple[str, float]]:
        """TF-IDF overlap ranking. Small, dependency free, good enough for a few dozen documents."""
        q = set(tokens(query))
        scored = [(d, sum(self._idf.get(w, 0) * min(tf[w], 2) for w in q)) for d, tf in self._tf.items()]
        return [(d, s) for d, s in sorted(scored, key=lambda x: -x[1])[:k] if s > 0]

    def context(self, query: str, k: int = 2) -> str:
        """Retrieved documents formatted for a prompt: `[doc-id]` then one sentence per line."""
        return "\n\n".join(f"[{d}]\n" + "\n".join(sentences(self.docs[d])) for d, _ in self.search(query, k))

    def check(self, c: Citation) -> str | None:
        """None if the citation is real, otherwise what is wrong with it."""
        if c.source not in self.docs:
            return f"source '{c.source}' does not exist"
        if not normalize(c.quote) or normalize(c.quote) not in self._norm[c.source]:
            return f"quote not found in '{c.source}': \"{c.quote[:60]}\""
        return None


def check_grounding(output: WorkerOutput, corpus: Corpus, min_citations: int = 1) -> list[str]:
    """Rule style violations for citations. Empty list means every claim is anchored."""
    problems = [p for c in output.citations if (p := corpus.check(c))]
    if len(output.citations) < min_citations:
        problems.insert(0, f"needs at least {min_citations} citation with an exact quote from the provided sources")
    return problems


def parse_context(context: str) -> dict[str, list[str]]:
    """Inverse of `Corpus.context`, used by the offline provider to cite what it was given."""
    docs: dict[str, list[str]] = {}
    for block in context.split("\n\n"):
        lines = block.splitlines()
        if lines and lines[0].startswith("[") and lines[0].endswith("]"):
            docs[lines[0][1:-1]] = lines[1:]
    return docs
