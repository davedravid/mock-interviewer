"""Embeddings: turning text into 768 numbers so similar meanings sit close together.

The embedder model (see models.py) was trained with a short task prefix on every text:
"search_document: " for the things being searched (stories) and
"search_query: " for what is searched with (a question or an answer).
Using the prefixes gives noticeably better matches.

The embedder role has no fallback (see models.py). If Ollama is not
running, callers get EmbedError and save the story without numbers;
`stories embed` fills them in later.
"""

from __future__ import annotations

from typing import Any, Callable

DIMENSIONS = 768


class EmbedError(RuntimeError):
    """Ollama could not embed (usually: it is not running)."""


def story_text(story: dict[str, Any]) -> str:
    """The one text a story is embedded from: what it is about, what happened and what came of it."""
    parts = [story.get("title", ""), story.get("situation", ""), story.get("action", ""), story.get("result", "")]
    if story.get("metrics"):
        parts.append("Metrics: " + "; ".join(story["metrics"]))
    if story.get("tags"):
        parts.append("Tags: " + ", ".join(story["tags"]))
    return "\n".join(p for p in parts if p)


class Embedder:
    def __init__(self, factory: Callable[[], Any] | None = None, label: str | None = None):
        if factory is None or label is None:
            from app.models import embedder_label, get_embedder

            factory, label = factory or get_embedder, label or embedder_label()
        self._factory, self.label = factory, label
        self._model = None

    def _embed(self, text: str) -> list[float]:
        try:
            if self._model is None:
                self._model = self._factory()
            vector = self._model.embed_query(text)
        except Exception as exc:  # noqa: BLE001
            raise EmbedError(f"Ollama could not embed ({type(exc).__name__}). Is Ollama running?") from None
        if len(vector) != DIMENSIONS:
            raise EmbedError(f"expected {DIMENSIONS} numbers, got {len(vector)}")
        return list(vector)

    def document(self, text: str) -> list[float]:
        return self._embed(f"search_document: {text}")

    def query(self, text: str) -> list[float]:
        return self._embed(f"search_query: {text}")


def as_pgvector(vector: list[float]) -> str:
    """pgvector reads a vector sent as text like "[0.1,0.2,...]"."""
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"
