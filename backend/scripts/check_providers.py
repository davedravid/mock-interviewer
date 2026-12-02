"""Ping every provider and model once and print OK / FAILED / SKIPPED.

Run from backend/:  uv run python scripts/check_providers.py
"""

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.models import (  # noqa: E402
    EMBEDDER,
    MissingKey,
    all_choices,
    build_chat_model,
    get_embedder,
    short_reason,
)
from app.settings import env  # noqa: E402

PROMPT = "Reply with just the word OK."


def row(name: str, status: str, seconds: float | None, detail: str) -> None:
    took = f"{seconds:5.1f}s" if seconds is not None else "    -"
    print(f"{status:8} {took}  {name:52} {detail}")


def check_chat() -> int:
    failed = 0
    for choice in all_choices():
        try:
            model = build_chat_model(choice)
        except MissingKey as e:
            row(choice.label(), "SKIPPED", None, str(e))
            continue
        start = time.perf_counter()
        try:
            reply = model.invoke(PROMPT)
            text = reply.content if isinstance(reply.content, str) else str(reply.content)
            row(choice.label(), "OK", time.perf_counter() - start, f"replied: {text.strip()[:40]!r}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            row(choice.label(), "FAILED", time.perf_counter() - start, short_reason(e))
    return failed


def check_embedder() -> int:
    start = time.perf_counter()
    try:
        vector = get_embedder().embed_query("hello")
        row(f"embedder {EMBEDDER.label()}", "OK", time.perf_counter() - start, f"{len(vector)} dims")
        return 0
    except Exception as e:  # noqa: BLE001
        row(f"embedder {EMBEDDER.label()}", "FAILED", time.perf_counter() - start, short_reason(e))
        return 1


def check_langsmith() -> int:
    if not env("LANGSMITH_API_KEY"):
        row("langsmith", "SKIPPED", None, "LANGSMITH_API_KEY is empty in .env")
        return 0
    from langsmith import Client

    start = time.perf_counter()
    try:
        list(Client().list_projects(limit=1))
        row("langsmith", "OK", time.perf_counter() - start, f"project {env('LANGSMITH_PROJECT')}")
        return 0
    except Exception as e:  # noqa: BLE001
        row("langsmith", "FAILED", time.perf_counter() - start, short_reason(e))
        return 1


def main() -> int:
    print(f"{'STATUS':8} {'TIME':>6}  {'PROVIDER:MODEL':52} DETAIL")
    failed = check_chat() + check_embedder() + check_langsmith()
    print(f"\n{failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
