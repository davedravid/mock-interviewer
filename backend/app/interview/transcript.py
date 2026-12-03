"""Saving a finished session as JSON, and the short summary printed at the end."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

TRANSCRIPT_DIR = Path(__file__).resolve().parents[2] / ".cache" / "transcripts"  # gitignored


def counts(values: dict[str, Any]) -> dict[str, Any]:
    records = values.get("questions", [])
    by = {s: sum(1 for r in records if r["status"] == s) for s in
          ("answered", "unanswered", "skipped", "timed_out")}
    by["not_reached"] = sum(1 for r in records if r["status"] in ("pending", "asked"))
    by["follow_ups"] = sum(r["follow_ups"] for r in records)
    by["minutes"] = round(values.get("active_seconds", 0.0) / 60, 1)
    by["questions"] = len(records)
    return by


def transcript_document(values: dict[str, Any], synced: bool = False) -> dict[str, Any]:
    """Everything Phase 2 and 3 need, minus the resume text (kept out of saved files).

    "synced" says whether this session is already in Supabase; the sync
    command uploads every copy where it is false.
    """
    setup = {k: v for k, v in (values.get("setup") or {}).items() if k != "resume_text"}
    return {
        "session_id": values.get("session_id"),
        "synced": synced,
        "status": values.get("status"),
        "setup": setup,
        "plan": values.get("plan"),
        "questions": values.get("questions", []),
        "summary": values.get("summary") or counts(values),
        "notes": values.get("notes", []),
        "story_suggestions": values.get("story_suggestions", []),
        "transcript": values.get("transcript", []),
    }


def save_transcript(values: dict[str, Any], folder: Path = TRANSCRIPT_DIR, synced: bool = False) -> Path:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{values['session_id']}.json"
    path.write_text(json.dumps(transcript_document(values, synced), indent=2, ensure_ascii=False),
                    encoding="utf-8")
    return path


def format_summary(values: dict[str, Any], path: Path | None) -> str:
    c = counts(values)
    ended = " (ended early)" if values.get("status") == "ended_early" else ""
    lines = [
        f"Session summary{ended}",
        f"  Questions: {c['answered']} answered, {c['skipped']} skipped, {c['timed_out']} timed out"
        + (f", {c['unanswered']} not answered" if c["unanswered"] else "")
        + (f", {c['not_reached']} not reached" if c["not_reached"] else "")
        + f" (of {c['questions']})",
        f"  Follow-ups used: {c['follow_ups']}",
        f"  Total time: {c['minutes']} minutes",
    ]
    if path:
        lines.append(f"  Transcript saved to {path}")
    suggestions = values.get("story_suggestions") or []
    if suggestions:
        lines.append("  Story suggestions:")
        lines += [f"    - {s['text']}" for s in suggestions]
    return "\n".join(lines)
