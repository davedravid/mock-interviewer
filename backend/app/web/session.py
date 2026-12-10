"""One interview driven from the web page, using the graph exactly as the CLI does.

The graph pauses with interrupt() whenever it needs you. The CLI reads your
answer from the terminal; here it arrives over the WebSocket. Either way the
graph is resumed with Command(resume=answer), saved after every answer, and
finished by the same finish_session() the CLI uses.

Everything in this class is ordinary blocking code. The WebSocket handler in
routes.py runs each call in a worker thread so the server stays responsive.
"""

from __future__ import annotations

from datetime import datetime, timezone

import base64
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from pydantic import ValidationError

UPLOAD_DIR = Path(__file__).resolve().parents[2] / ".cache" / "uploads"  # gitignored, emptied after reading
RESUME_TYPES = (".pdf", ".txt", ".md")
MAX_RESUME_BYTES = 5_000_000
Say = Callable[..., None]


class SetupError(Exception):
    """The setup form has a problem; the message is shown on the page."""


def _quiet(*_args, **_kwargs) -> None:
    pass


def _default_graph():
    from app.cli import SESSIONS_DB
    from app.interview.graph import Deps, build_graph, sqlite_checkpointer

    return build_graph(Deps(), sqlite_checkpointer(SESSIONS_DB))


def _default_saver():
    from app.cli import _make_saver

    return _make_saver()


def save_resume(resume: dict[str, Any] | None, what: str = "resume") -> Path | None:
    """An uploaded file (the resume or the job description) as a temporary file, or None. The caller deletes it."""
    if not resume or not resume.get("data"):
        return None
    suffix = Path(resume.get("name") or "").suffix.lower()
    if suffix not in RESUME_TYPES:
        raise SetupError(f"The {what} must be a {', '.join(RESUME_TYPES)} file.")
    try:
        data = base64.b64decode(resume["data"], validate=True)
    except (ValueError, TypeError):
        raise SetupError(f"The {what} file could not be read.") from None
    if len(data) > MAX_RESUME_BYTES:
        raise SetupError(f"The {what} file is over 5 MB.")
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    path = UPLOAD_DIR / f"{uuid.uuid4()}{suffix}"
    path.write_bytes(data)
    return path


def setup_from_form(form: dict[str, Any]):
    """A SessionSetup from the page's form. Raises SetupError with every problem in one message."""
    from app.session.setup import SessionSetup

    path = save_resume(form.get("resume"))
    jd_path = save_resume(form.get("jd"), "job description")
    jd = str(jd_path) if jd_path else (str(form.get("jd_text") or "").strip() or None)
    try:
        minutes = int(form.get("minutes") or 30)
        return SessionSetup.from_inputs(
            candidate_name=form.get("name") or "", resume=str(path) if path else None,
            target_role=form.get("role") or "", company=form.get("company") or "",
            round_type=form.get("round") or "", seniority=form.get("seniority") or "", length_minutes=minutes,
            practice_test=bool(form.get("practice_test")),
            interviewer_name=str(form.get("interviewer") or "").strip()[:40] or None,
            job_description=jd, difficulty="tough" if form.get("difficulty") == "tough" else "standard")
    except ValidationError as exc:
        problems = []
        for err in exc.errors():
            field = ".".join(str(p) for p in err["loc"])
            msg = err["msg"].removeprefix("Value error, ")
            problems.append(f"{field}: {msg}" if field else msg)
        raise SetupError("; ".join(problems)) from None
    except ValueError:
        raise SetupError("Length must be a number of minutes.") from None
    finally:
        for p in (path, jd_path):
            if p:
                p.unlink(missing_ok=True)


class WebInterview:
    def __init__(self, graph=None, saver=None, brief_for=None, load_memory=None, finish=None):
        from app.cli import _brief_for, _load_memory, finish_session

        self.graph = graph or _default_graph()
        self.saver = saver or _default_saver()
        self.brief_for = brief_for or _brief_for
        self.load_memory = load_memory or _load_memory
        self.finish_fn = finish or finish_session
        self.config: dict | None = None
        self.payload: dict | None = None
        self.sent = 0  # transcript turns already sent to the page
        self.plan_sent = False

    # --- what the page gets --------------------------------------------------------------

    @property
    def session_id(self) -> str | None:
        return self.config["configurable"]["thread_id"] if self.config else None

    def values(self) -> dict[str, Any]:
        return dict(self.graph.get_state(self.config).values) if self.config else {}

    def events(self) -> list[dict[str, Any]]:
        """New turns since the last call, then whose turn it is."""
        from app.planning.planner import RoundPlan, format_plan

        values = self.values()
        out: list[dict[str, Any]] = []
        if values.get("plan") and not self.plan_sent:
            plan = values["plan"]
            out.append({"type": "plan", "session_id": self.session_id,
                        "text": format_plan(RoundPlan.model_validate(plan)),
                        "company": plan.get("company"), "role": plan.get("role"),
                        "round_type": plan.get("round_type"), "length_minutes": plan.get("length_minutes"),
                        "questions": len(plan.get("questions") or [])})
            self.plan_sent = True
        for turn in values.get("transcript", [])[self.sent:]:
            out.append({"type": "turn", "speaker": turn["speaker"], "kind": turn["kind"], "text": turn["text"],
                        "turn_id": turn["turn_id"]})
        self.sent = len(values.get("transcript", []))
        if self.payload is None:
            out.append({"type": "finished", "session_id": self.session_id})
        else:
            total = len((values.get("plan") or {}).get("questions") or [])
            out.append({"type": "your_turn", "kind": self.payload.get("type", "answer"),
                        "prompt": self.payload.get("prompt", ""),
                        "question": min(int(values.get("q_index") or 0) + 1, total) if total else None,
                        "of": total or None})
        return out

    def _save(self) -> None:
        values = self.values()
        if values.get("transcript"):
            self.saver.save(values)

    # --- the session ----------------------------------------------------------------------

    def start(self, form: dict[str, Any], say: Say = _quiet) -> list[dict[str, Any]]:
        from app.cli import _print_setup
        from app.interview.graph import initial_state, pending_interrupt, run_config

        setup = setup_from_form(form)
        _print_setup(setup, say)
        brief = self.brief_for(setup, SimpleNamespace(refresh=False, official_site=None), say)
        memory = self.load_memory(setup, say)
        say("Planning the round...")
        self.config = run_config(setup.session_id)
        self.payload = pending_interrupt(self.graph.invoke(initial_state(setup, brief, memory), self.config))
        self._save()
        return self.events()

    def resume(self, session_id: str) -> list[dict[str, Any]]:
        """Pick up a saved session: the last few turns, then the question it was waiting on."""
        from app.interview.graph import run_config

        self.config = run_config(session_id.strip())
        snap = self.graph.get_state(self.config)
        if not snap.values:
            self.config = None
            raise SetupError(f"No saved session with id {session_id}.")
        waiting = [i.value for task in snap.tasks for i in task.interrupts]
        if not waiting:
            self.config = None
            raise SetupError("That session has already finished.")
        self.payload = waiting[0]
        self.plan_sent = True
        self.sent = max(0, len(snap.values.get("transcript", [])) - 3)
        return self.events()

    def answer(self, text: str) -> list[dict[str, Any]]:
        from langgraph.types import Command

        from app.interview.graph import pending_interrupt

        if self.payload is None:
            raise SetupError("The interview is not waiting for an answer.")
        self.payload = pending_interrupt(self.graph.invoke(Command(resume=text), self.config))
        self._save()
        return self.events()

    def end_early(self) -> list[dict[str, Any]]:
        """End the interview now, like the interviewer ending it: the usual ending and grading follow.

        The graph is paused waiting for an answer. Writing the end node's update in its
        place finishes the run there, with the goodbye line and status ended_early.
        """
        from app.interview import interviewer as say
        from app.interview.graph import _turn

        if self.config is None or self.payload is None:
            raise SetupError("The interview is not running.")
        values = self.values()
        now = datetime.now(timezone.utc).timestamp()
        turn = _turn(values, 0, "interviewer", "end", say.END_EARLY_LINE, now, by="code")
        self.graph.update_state(self.config, {"transcript": [turn], "status": "ended_early", "last_turn_at": now},
                                as_node="end")
        self.payload = None
        self._save()
        return self.events()

    def stop(self) -> bool:
        """Save now, like /quit in the CLI. Returns True when it reached Supabase."""
        _, synced = self.saver.save(self.values(), final=True)
        return synced

    def finish(self, say: Say) -> bool:
        self.report = None

        def keep(debrief, grades):
            self.report = report(debrief, grades)

        return self.finish_fn(self.values(), self.saver, say=say, on_graded=keep)


def report(debrief: dict[str, Any], grades: dict[str, Any] | None) -> dict[str, Any]:
    """The debrief as data, so the page can draw score cards. Same facts as format_debrief."""
    from app.grading.debrief import DIMENSIONS

    def item(i: dict[str, Any]) -> dict[str, Any]:
        return {"position": i.get("position"), "dimension": DIMENSIONS.get(i.get("dimension"), i.get("dimension")),
                "score": i.get("score"), "reason": i.get("reason"), "quote": i.get("quote")}

    questions = []
    for q in (grades or {}).get("questions", []):
        scores = {d: s.get("score") for d, s in (q.get("scores") or {}).items()}
        questions.append({"position": q.get("position"), "question_id": q.get("question_id"),
                          "graded": q.get("status") == "graded", "scores": scores})
    w = debrief.get("weakest") or None
    return {
        "summary": debrief.get("summary"),
        "dimensions": dict(DIMENSIONS),
        "questions": questions,
        "strengths": [item(i) for i in debrief.get("strengths") or []],
        "fixes": [item(i) for i in debrief.get("fixes") or []],
        "weakest": w and {"position": w.get("position"), "average": w.get("average"), "question": w.get("bank_text"),
                          "story_title": w.get("story_title"), "story_why": w.get("story_why"),
                          "outline": w.get("outline") or []},
        "suggestions_line": debrief.get("suggestions_line"),
        "graded_by": debrief.get("graded_by"),
    }


def timed(fn: Callable[[], Any]) -> tuple[Any, float]:
    start = time.perf_counter()
    out = fn()
    return out, round((time.perf_counter() - start) * 1000)
