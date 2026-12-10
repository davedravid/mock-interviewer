"""The interview as a LangGraph graph.

    START -> confirm_company -> plan -> intro -> ask -> wait_for_answer -> triage -> (route)

    route:  follow_up | clarify | nudge | reask | repeat | redirect  -> wait_for_answer
            move_on  -> ask (next question) or wrap_up (none left)
            wrap_up  -> wait_for_closing -> closing -> END
            end      -> END  (second abusive or unrelated answer)

The graph pauses with interrupt() whenever it needs the candidate:
confirm_company (only when research found a different company),
wait_for_answer and wait_for_closing. The checkpointer saves the state at
every step, so a closed or crashed session picks up at the same place
with its session id.

Time: each answer adds the gap since the last turn to the clock, capped
at MAX_GAP_SECONDS, so time away from the keyboard (or a crash) does not
eat the session. A question over its minutes moves on. Near the end of
the session, the next answer goes to wrap_up.
"""

from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.interview import interviewer as say
from app.interview.state import InterviewState, QuestionRecord, Triage, Turn, iso, new_counters
from app.interview.triage import triage_answer
from app.planning.bank import QuestionBank
from app.planning.planner import planner_node, reserve_minutes

MAX_FOLLOW_UPS = 2
TOUGH_FOLLOW_UPS = 3  # the "tough" setting allows one more
CHALLENGE_BEFORE = 0.7  # a complete answer is pushed back on only in the first 70% of its question's time
MAX_CLARIFICATIONS = 2
MAX_GAP_SECONDS = 300  # a longer silence counts as 5 minutes
YES = ("y", "yes", "yeah", "yep", "sure", "correct", "right")


def _default_triage_chat():
    from app.models import get_chat

    return get_chat("triage", json_mode=True)


def _default_interviewer_chat():
    from app.models import get_chat

    return get_chat("interviewer")


def _default_research(company: str, role: str):
    from app.research.brief import build_brief

    return build_brief(company, role)


@dataclass
class Deps:
    """What the nodes call out to. Tests swap these for fakes."""

    triage_chat: Callable[[], Any] = _default_triage_chat
    interviewer_chat: Callable[[], Any] = _default_interviewer_chat
    planner_chat: Callable[[], Any] | None = None  # None means the planner's own default
    research: Callable[[str, str], Any] = _default_research
    clock: Callable[[], float] = time.time
    bank: QuestionBank | None = None
    extra: dict[str, Any] = field(default_factory=dict)


# --- small helpers ---------------------------------------------------------------------


def _turn(state: InterviewState, n: int, speaker: str, kind: str, text: str, now: float,
          question_id: str | None = None, triage: Triage | None = None, by: str | None = None) -> dict[str, Any]:
    """A new transcript turn. n counts turns already added in this same node."""
    number = len(state.get("transcript", [])) + n + 1
    return Turn(turn_id=f"t{number:03d}", speaker=speaker, kind=kind, text=text, timestamp=iso(now),
                question_id=question_id, triage=triage, by=by).model_dump(mode="json")


def _question(state: InterviewState) -> dict[str, Any]:
    q = dict(state["plan"]["questions"][state["q_index"]])
    q["from_resume"] = state["plan"]["round_type"] == "experience"
    q["round_type"] = state["plan"]["round_type"]
    return q


def _records(state: InterviewState) -> list[dict[str, Any]]:
    return [dict(r) for r in state.get("questions", [])]


def _wrap_at_seconds(length_minutes: int) -> float:
    """When the session should wrap up: a couple of minutes before the end."""
    margin = min(2, reserve_minutes(length_minutes))
    return (length_minutes - margin) * 60


def decide(label: str, *, counters: dict[str, int], abuse_count: int, active_seconds: float,
           question_seconds: float, question_minutes: int, length_minutes: int,
           max_follow_ups: int = MAX_FOLLOW_UPS, can_challenge: bool = False) -> tuple[str, str | None]:
    """Where to go after triage, and the question's new status (None leaves it as it is).

    Kept as a plain function so every rule can be tested on its own.
    """
    finished = "answered" if label == "complete" else "timed_out"
    if label == "check_in":
        # A mic check or a request for a moment: answer it and wait. No counter, no time rule.
        return "acknowledge", None
    if label == "abuse_or_unrelated" and abuse_count >= 2:
        return "end", None
    if active_seconds >= _wrap_at_seconds(length_minutes):
        return "wrap_up", finished
    if question_seconds > question_minutes * 60 and label != "repeat_request":
        return "move_on", finished
    if label == "complete":
        # A complete answer gets one pushback on its weakest point, if there is time and room for it.
        if (can_challenge and counters.get("challenges", 0) == 0 and counters["follow_ups"] < max_follow_ups
                and question_seconds < question_minutes * 60 * CHALLENGE_BEFORE):
            return "challenge", None
        return "move_on", "answered"
    if label in ("vague_or_shallow", "off_topic", "too_long"):
        if counters["follow_ups"] < max_follow_ups:
            return "follow_up", None
        return "move_on", "answered"
    if label == "dont_know":
        return ("nudge", None) if counters["nudges"] == 0 else ("move_on", "unanswered")
    if label == "clarifying_question":
        return "clarify", None
    if label == "skip_request":
        return "move_on", "skipped"
    if label == "empty":
        return ("reask", None) if counters["reasks"] == 0 else ("move_on", "unanswered")
    if label == "abuse_or_unrelated":
        return "redirect", None
    if label == "repeat_request":
        return "repeat", None
    return "move_on", "answered"


# --- the graph -----------------------------------------------------------------------


def build_graph(deps: Deps | None = None, checkpointer=None):
    deps = deps or Deps()

    def confirm_company(state: InterviewState) -> dict[str, Any]:
        brief = state.get("brief")
        if not brief:
            return {}
        part = next((p for p in (brief["company_part"], brief["role_part"])
                     if p.get("status") == "wrong_company" and (p.get("note") or "").endswith("Did you mean that?")),
                    None)
        if part is None:
            return {}
        reply = interrupt({"type": "confirm_company", "prompt": f"{part['note']} (yes/no)"})
        setup = dict(state["setup"])
        notes = list(state.get("notes", []))
        if str(reply).strip().lower().rstrip(".!").startswith(YES):
            setup["company"] = part["results_about"]
            new_brief = deps.research(setup["company"], setup["target_role"])
            notes.append(f"Using {setup['company']}, as you confirmed.")
            return {"setup": setup, "notes": notes,
                    "brief": new_brief.model_dump(mode="json") if hasattr(new_brief, "model_dump") else new_brief}
        notes.append(f"Running a general round for {setup['company']}, with no company facts.")
        return {"brief": None, "notes": notes}

    def plan(state: InterviewState) -> dict[str, Any]:
        update = planner_node(state, chat_factory=deps.planner_chat, bank=deps.bank)
        records = [QuestionRecord(position=q["position"], question_id=q["bank_id"]).model_dump()
                   for q in update["plan"]["questions"]]
        return {**update, "questions": records, "q_index": 0, "counters": new_counters(), "abuse_count": 0,
                "status": "interviewing", "active_seconds": 0.0, "question_seconds": 0.0}

    def intro(state: InterviewState) -> dict[str, Any]:
        now = deps.clock()
        s, p = state["setup"], state["plan"]
        first = s["candidate_name"].split()[0]
        me = (s.get("interviewer_name") or "").strip()
        hello = f"Hi {first}, I am {me}. Thanks for making the time." if me else f"Hi {first}. Thanks for making the time."
        text = (f"{hello} This is a {s['length_minutes']} minute {p['round_type'].replace('_', ' ')} round "
                f"for the {s['target_role']} role at {s['company']}, with {len(p['questions'])} questions. "
                f"Take your time, and ask me if anything is unclear.")
        return {"transcript": [_turn(state, 0, "interviewer", "intro", text, now, by="code")], "last_turn_at": now}

    def ask(state: InterviewState) -> dict[str, Any]:
        # The plan's full question, word for word: the scenario cannot drift.
        now = deps.clock()
        q = _question(state)
        records = _records(state)
        records[state["q_index"]]["status"] = "asked"
        return {"transcript": [_turn(state, 0, "interviewer", "ask", q["text"], now, q["bank_id"], by="code")],
                "questions": records, "counters": new_counters(), "question_seconds": 0.0, "last_turn_at": now}

    def wait_for_answer(state: InterviewState) -> dict[str, Any]:
        last = state["transcript"][-1]
        answer = interrupt({"type": "answer", "prompt": last["text"], "question_id": last.get("question_id")})
        return {"answer": "" if answer is None else str(answer), "answer_at": deps.clock()}

    def triage(state: InterviewState) -> dict[str, Any]:
        q = _question(state)
        answer = state.get("answer") or ""
        now = state.get("answer_at") or deps.clock()
        gap = min(max(0.0, now - (state.get("last_turn_at") or now)), MAX_GAP_SECONDS)
        active = state.get("active_seconds", 0.0) + gap
        q_seconds = state.get("question_seconds", 0.0) + gap

        result = triage_answer(answer, q, state["transcript"], deps.triage_chat)
        abuse = state.get("abuse_count", 0) + (1 if result.label == "abuse_or_unrelated" else 0)
        route, status = decide(result.label, counters=state["counters"], abuse_count=abuse, active_seconds=active,
                               question_seconds=q_seconds, question_minutes=q["minutes"],
                               length_minutes=state["setup"]["length_minutes"],
                               max_follow_ups=TOUGH_FOLLOW_UPS if state["setup"].get("difficulty") == "tough"
                               else MAX_FOLLOW_UPS,
                               can_challenge=q["round_type"] != "screening" and q.get("kind") != "opener")
        records = _records(state)
        rec = records[state["q_index"]]
        rec["seconds"], rec["last_label"] = round(q_seconds, 1), result.label
        if status:
            rec["status"] = status
        kind = "check_in" if result.label == "check_in" else "answer"  # check_ins are never graded
        turn = _turn(state, 0, "candidate", kind, answer, now, q["bank_id"], triage=result)
        return {"transcript": [turn], "questions": records, "abuse_count": abuse, "route": route,
                "last_triage": result.model_dump(), "active_seconds": active, "question_seconds": q_seconds,
                "last_turn_at": now}

    def _interviewer_turn(state, kind, text, by="code", counter=None, record_follow_up=False):
        now = deps.clock()
        q = _question(state)
        update: dict[str, Any] = {"transcript": [_turn(state, 0, "interviewer", kind, text, now, q["bank_id"], by=by)],
                                  "last_turn_at": now}
        if counter:
            counters = dict(state["counters"])
            counters[counter] += 1
            update["counters"] = counters
        if record_follow_up:
            records = _records(state)
            records[state["q_index"]]["follow_ups"] += 1
            update["questions"] = records
        return update

    def follow_up(state: InterviewState) -> dict[str, Any]:
        t = state["last_triage"]
        text, who = say.follow_up_line(_question(state), state["transcript"], state.get("answer") or "",
                                       t.get("missing", []), deps.interviewer_chat, too_long=t["label"] == "too_long",
                                       off_topic=t["label"] == "off_topic")
        return _interviewer_turn(state, "follow_up", text, who, "follow_ups", record_follow_up=True)

    def challenge(state: InterviewState) -> dict[str, Any]:
        # A pushback on a complete answer: a follow-up aimed at its weakest point.
        text, who = say.follow_up_line(_question(state), state["transcript"], state.get("answer") or "",
                                       state["last_triage"].get("missing", []), deps.interviewer_chat,
                                       challenge=True)
        update = _interviewer_turn(state, "follow_up", text, who, "follow_ups", record_follow_up=True)
        update["counters"]["challenges"] = update["counters"].get("challenges", 0) + 1
        return update

    def clarify(state: InterviewState) -> dict[str, Any]:
        if state["counters"]["clarifications"] >= MAX_CLARIFICATIONS:
            return _interviewer_turn(state, "clarify", say.CLARIFY_LIMIT_LINE, "code", "clarifications")
        text, who = say.clarify_line(_question(state), state["transcript"], state.get("answer") or "",
                                     deps.interviewer_chat)
        return _interviewer_turn(state, "clarify", text, who, "clarifications")

    def nudge(state: InterviewState) -> dict[str, Any]:
        return _interviewer_turn(state, "nudge", say.NUDGE_LINE, counter="nudges")

    def reask(state: InterviewState) -> dict[str, Any]:
        return _interviewer_turn(state, "reask", _question(state)["text"], counter="reasks")

    def repeat(state: InterviewState) -> dict[str, Any]:
        # Word for word, no model, and it does not count as a clarification.
        return _interviewer_turn(state, "repeat", _question(state)["text"])

    def acknowledge(state: InterviewState) -> dict[str, Any]:
        return _interviewer_turn(state, "acknowledge", say.check_in_line(state.get("answer") or ""))

    def redirect(state: InterviewState) -> dict[str, Any]:
        return _interviewer_turn(state, "redirect", f"{say.REDIRECT_LINE} {_question(state)['text']}")

    def move_on(state: InterviewState) -> dict[str, Any]:
        nxt = state["q_index"] + 1
        if nxt >= len(state["plan"]["questions"]):
            return {}
        now = deps.clock()
        if (state.get("last_triage") or {}).get("label") == "skip_request":
            line = say.SKIP_LINE
        else:
            line = say.MOVE_ON_LINES[state["q_index"] % len(say.MOVE_ON_LINES)]
        return {"transcript": [_turn(state, 0, "interviewer", "move_on", line, now, by="code")],
                "q_index": nxt, "last_turn_at": now}

    def wrap_up(state: InterviewState) -> dict[str, Any]:
        now = deps.clock()
        return {"transcript": [_turn(state, 0, "interviewer", "wrap_up", say.WRAP_UP_LINE, now, by="code")],
                "status": "wrapping_up", "last_turn_at": now}

    def wait_for_closing(state: InterviewState) -> dict[str, Any]:
        reply = interrupt({"type": "closing", "prompt": state["transcript"][-1]["text"]})
        return {"answer": "" if reply is None else str(reply), "answer_at": deps.clock()}

    def closing(state: InterviewState) -> dict[str, Any]:
        answer = (state.get("answer") or "").strip()
        now = state.get("answer_at") or deps.clock()
        gap = min(max(0.0, now - (state.get("last_turn_at") or now)), MAX_GAP_SECONDS)
        turns = []
        words = re.sub(r"[^\w\s]", " ", answer.lower()).split()
        none = not words or (len(words) <= 5 and words[0] in ("no", "nope", "nah", "none", "nothing"))
        if answer:
            turns.append(_turn(state, 0, "candidate", "closing_answer", answer, now))
        line = say.CLOSING_NONE_LINE if none else say.CLOSING_LINE
        turns.append(_turn(state, len(turns), "interviewer", "closing", line, now, by="code"))
        return {"transcript": turns, "status": "done", "active_seconds": state.get("active_seconds", 0.0) + gap,
                "last_turn_at": now}

    def end(state: InterviewState) -> dict[str, Any]:
        now = deps.clock()
        return {"transcript": [_turn(state, 0, "interviewer", "end", say.END_EARLY_LINE, now, by="code")],
                "status": "ended_early", "last_turn_at": now}

    g = StateGraph(InterviewState)
    for name, fn in [("confirm_company", confirm_company), ("plan", plan), ("intro", intro), ("ask", ask),
                     ("wait_for_answer", wait_for_answer), ("triage", triage), ("follow_up", follow_up), ("challenge", challenge),
                     ("clarify", clarify), ("nudge", nudge), ("reask", reask), ("repeat", repeat),
                     ("redirect", redirect), ("acknowledge", acknowledge), ("move_on", move_on), ("wrap_up", wrap_up),
                     ("wait_for_closing", wait_for_closing), ("closing", closing), ("end", end)]:
        g.add_node(name, fn)

    g.add_edge(START, "confirm_company")
    g.add_edge("confirm_company", "plan")
    g.add_edge("plan", "intro")
    g.add_edge("intro", "ask")
    g.add_edge("ask", "wait_for_answer")
    g.add_edge("wait_for_answer", "triage")
    g.add_conditional_edges("triage", lambda s: s["route"],
                            ["follow_up", "challenge", "clarify", "nudge", "reask", "repeat", "redirect", "acknowledge",
                             "move_on", "wrap_up", "end"])
    for name in ("follow_up", "challenge", "clarify", "nudge", "reask", "repeat", "redirect", "acknowledge"):
        g.add_edge(name, "wait_for_answer")
    g.add_conditional_edges("move_on",
                            lambda s: "ask" if s["q_index"] < len(s["plan"]["questions"]) and
                            s["transcript"][-1]["kind"] == "move_on" else "wrap_up",
                            ["ask", "wrap_up"])
    g.add_edge("wrap_up", "wait_for_closing")
    g.add_edge("wait_for_closing", "closing")
    g.add_edge("closing", END)
    g.add_edge("end", END)
    return g.compile(checkpointer=checkpointer)


# --- running it ------------------------------------------------------------------------


def sqlite_checkpointer(path: str | Path):
    from langgraph.checkpoint.sqlite import SqliteSaver

    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return SqliteSaver(sqlite3.connect(str(path), check_same_thread=False))


def run_config(session_id: str) -> dict[str, Any]:
    """One thread per session. LangSmith groups the runs into one thread by session_id."""
    return {"configurable": {"thread_id": session_id},
            "metadata": {"session_id": session_id, "thread_id": session_id},
            "run_name": "interview"}


def initial_state(setup, brief, memory: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"session_id": setup.session_id, "setup": setup.model_dump(mode="json"),
            "brief": brief.model_dump(mode="json") if brief is not None else None, "memory": memory,
            "notes": [], "status": "planning", "transcript": []}


def pending_interrupt(result: dict[str, Any]) -> dict[str, Any] | None:
    """The payload the graph is waiting on, or None when it has finished."""
    items = result.get("__interrupt__") or []
    return items[0].value if items else None
