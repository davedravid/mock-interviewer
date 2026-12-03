"""Grade a session, save the scores and the debrief, and read them back."""

from __future__ import annotations

from typing import Any, Callable

from langsmith import traceable

from app.grading.debrief import build_debrief
from app.grading.grader import grade_rows, grade_session
from app.storage.supabase_store import Store


def _trace_inputs(inputs: dict[str, Any]) -> dict[str, Any]:
    """Only the session id goes into the trace input; the model calls inside carry what each one saw."""
    return {"session_id": (inputs.get("values") or {}).get("session_id")}


# One trace per graded session: every grader call (and the outline call) nests inside it.
@traceable(name="grade_session", process_inputs=_trace_inputs, process_outputs=lambda out: {"graded": True})
def grade_and_save(store: Store, user_id: str, values: dict[str, Any], *, chat_factory: Callable | None = None,
                   bank=None, suggestions: list[dict[str, Any]] | None = None,
                   suggestions_reason: str | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Grade every answer, replace any old scores for the session and save the debrief.

    Raises GradeFailed (nothing saved) when the grader cannot run.
    """
    grades = grade_session(values, chat_factory)
    debrief = build_debrief(values, grades, bank=bank, suggestions=suggestions,
                            suggestions_reason=suggestions_reason, chat_factory=chat_factory)
    sid = values["session_id"]
    store.delete("grades", user_id, {"session_id": sid})
    store.upsert("grades", grade_rows(user_id, sid, grades))
    store.update("sessions", user_id, {"session_id": sid}, {"debrief": debrief, "graded_at": grades["graded_at"]})
    return grades, debrief


def grades_from_rows(rows: list[dict[str, Any]], values: dict[str, Any]) -> dict[str, Any]:
    """The grade_session shape rebuilt from saved grade rows, for showing a saved debrief."""
    plan = {q["bank_id"]: q for q in (values.get("plan") or {}).get("questions", [])}
    by_q: dict[str, dict[str, Any]] = {}
    for r in rows:
        by_q.setdefault(r["question_id"], {})[r["dimension"]] = {
            "score": r["score"], "reason": r.get("reason") or "", "quote": r.get("quote"), "turn_id": r.get("turn_id"),
            "verified": r["verified"], "low_confidence": r["low_confidence"], "graded_by": r.get("graded_by")}
    questions = []
    for rec in sorted(values.get("questions") or [], key=lambda r: r["position"]):
        qid = rec["question_id"]
        item = {"question_id": qid, "position": rec["position"], "bank_text": plan.get(qid, {}).get("bank_text", ""),
                "status": "graded" if qid in by_q else "not answered", "question_status": rec["status"]}
        if qid in by_q:
            item["scores"] = by_q[qid]
        questions.append(item)
    who = sorted({s.get("graded_by") or "" for q in by_q.values() for s in q.values()} - {""})
    return {"questions": questions, "graded_by": ", ".join(who) or "nobody",
            "graded_at": values.get("graded_at") or ""}
