"""What the interview graph remembers between steps.

Everything in the state is plain JSON (dicts, lists, strings, numbers). That
keeps three things simple: the SQLite checkpointer can save it, the JSON
transcript is a straight dump, and Phase 2 can write each turn as one
Supabase row without reshaping it.

The Pydantic models below describe the shapes and check them when a turn
or question record is made. In the state they are stored as dicts.
"""

from __future__ import annotations

from datetime import datetime, timezone
from operator import add
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

Label = Literal[
    "complete", "vague_or_shallow", "off_topic", "too_long", "dont_know", "clarifying_question",
    "skip_request", "abuse_or_unrelated", "empty",
    "repeat_request",  # handled in code, never by the model
    "check_in",  # "can you hear me", "one second": code first, the model for other wordings
]
MODEL_LABELS = (
    "complete", "vague_or_shallow", "off_topic", "too_long", "dont_know", "clarifying_question",
    "skip_request", "abuse_or_unrelated", "empty", "check_in",
)

TurnKind = Literal[
    "intro", "ask", "answer", "follow_up", "clarify", "nudge", "reask", "repeat", "redirect",
    "move_on", "wrap_up", "closing_answer", "closing", "end",
    "check_in",     # the candidate checking the line or asking for a moment (never graded)
    "acknowledge",  # the interviewer's reply to a check_in
]

Status = Literal["planning", "interviewing", "wrapping_up", "done", "ended_early"]
QuestionStatus = Literal["pending", "asked", "answered", "unanswered", "skipped", "timed_out"]


class Triage(BaseModel):
    """Why the interviewer did what it did after an answer. Phase 3 uses these as eval data."""

    label: Label
    reason: str = ""
    missing: list[str] = Field(default_factory=list)  # rubric points the answer did not cover
    by: str = "model"  # "code" for empty, too_long and repeat requests, or the model label


class Turn(BaseModel):
    turn_id: str  # t001, t002 ... the grader quotes by this
    speaker: Literal["interviewer", "candidate"]
    kind: TurnKind
    text: str  # exactly what was said
    timestamp: str  # ISO 8601, UTC
    question_id: str | None = None  # the plan question this turn belongs to
    triage: Triage | None = None  # on candidate answers only
    by: str | None = None  # who wrote an interviewer line: "code", a model label or "fallback"


class QuestionRecord(BaseModel):
    position: int
    question_id: str
    status: QuestionStatus = "pending"
    follow_ups: int = 0
    seconds: float = 0.0
    last_label: str | None = None


class InterviewState(TypedDict, total=False):
    session_id: str
    setup: dict[str, Any]  # SessionSetup
    brief: dict[str, Any] | None  # CompanyBrief
    notes: list[str]  # things the CLI should show, like the company confirmation result
    memory: dict[str, Any] | None  # what the planner knows from past sessions (app.memory), or None
    plan: dict[str, Any] | None  # RoundPlan
    questions: list[dict[str, Any]]  # QuestionRecord per plan question, replaced whole
    q_index: int
    counters: dict[str, int]  # per question: follow_ups, nudges, reasks, clarifications, challenges
    abuse_count: int
    status: Status
    transcript: Annotated[list[dict[str, Any]], add]  # Turn dicts, only ever appended
    answer: str | None  # the latest candidate answer, until triage files it
    answer_at: float | None
    route: str | None  # where triage sent the session
    last_triage: dict[str, Any] | None
    active_seconds: float  # interview time used, gaps capped so a closed laptop does not count
    question_seconds: float  # time used on the current question
    last_turn_at: float | None  # clock time of the last turn


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds")


def new_counters() -> dict[str, int]:
    return {"follow_ups": 0, "nudges": 0, "reasks": 0, "clarifications": 0, "challenges": 0}
