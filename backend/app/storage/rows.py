"""Turns the interview state into table rows. Pure functions, no network.

The same functions serve a live session (the graph state, which still holds
the resume text) and a sync from a local JSON file (which does not). Every
row carries user_id.
"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any

from app.interview.transcript import counts

# Fixed namespace so the same user and resume always give the same resume_id.
_RESUME_NS = uuid.UUID("6f1c0f52-3f7e-4b55-9a51-0d2c8f0a7e11")
FINISHED = ("done", "ended_early")


def clean_setup(setup: dict[str, Any]) -> dict[str, Any]:
    """The setup as stored: no resume text, and the resume file name without its folder."""
    out = {k: v for k, v in setup.items() if k != "resume_text"}
    source = out.get("resume_source")
    if source and source not in ("none", "pasted text"):
        out["resume_source"] = Path(source).name
    return out


def resume_row(user_id: str, setup: dict[str, Any]) -> dict[str, Any] | None:
    text = (setup.get("resume_text") or "").strip()
    if not text:
        return None
    from app.planning.planner import resume_lines

    lines = resume_lines(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return {
        "resume_id": str(uuid.uuid5(_RESUME_NS, f"{user_id}:{digest}")),
        "user_id": user_id,
        "source": clean_setup(setup).get("resume_source"),
        "text": text,
        "bullets": [{"id": k, "text": v.text, "heading": v.heading} for k, v in lines.items.items()],
        "content_hash": digest,
    }


def session_row(user_id: str, values: dict[str, Any], resume_id: str | None) -> dict[str, Any]:
    setup = values["setup"]
    turns = values.get("transcript") or []
    status = values.get("status") or "planning"
    return {
        "session_id": values["session_id"],
        "user_id": user_id,
        "resume_id": resume_id,
        "candidate_name": setup["candidate_name"],
        "is_test": bool(setup.get("practice_test")),
        "company": setup["company"],
        "target_role": setup["target_role"],
        "role_id": setup.get("role_id") or "product_manager",
        "seniority": setup["seniority"],
        "round_type": setup["round_type"],
        "length_minutes": setup["length_minutes"],
        "setup": clean_setup(setup),
        "plan": values.get("plan"),
        "notes": values.get("notes") or [],
        "status": status,
        "summary": values.get("summary") or counts(values),
        "started_at": turns[0]["timestamp"] if turns else setup.get("created_at"),
        "ended_at": turns[-1]["timestamp"] if turns and status in FINISHED else None,
        "story_suggestions": values.get("story_suggestions") or [],
    }


def turn_rows(user_id: str, values: dict[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for t in values.get("transcript") or []:
        triage = t.get("triage") or {}
        rows.append({
            "session_id": values["session_id"],
            "turn_id": t["turn_id"],
            "user_id": user_id,
            "speaker": t["speaker"],
            "kind": t["kind"],
            "text": t["text"],
            "spoken_at": t["timestamp"],
            "question_id": t.get("question_id"),
            "triage_label": triage.get("label"),
            "triage_reason": triage.get("reason"),
            "triage_missing": triage.get("missing") if triage else None,
            "triage_by": triage.get("by"),
            "written_by": t.get("by"),
        })
    return rows


def question_rows(user_id: str, values: dict[str, Any]) -> list[dict[str, Any]]:
    planned = {q["bank_id"]: q["minutes"] for q in (values.get("plan") or {}).get("questions", [])}
    return [{
        "session_id": values["session_id"],
        "question_id": r["question_id"],
        "user_id": user_id,
        "position": r["position"],
        "status": r["status"],
        "follow_ups": r.get("follow_ups", 0),
        "minutes_planned": planned.get(r["question_id"]),
        "minutes_used": round(r.get("seconds", 0.0) / 60, 1),
        "last_label": r.get("last_label"),
    } for r in values.get("questions") or []]
