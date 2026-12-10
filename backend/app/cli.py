"""Command line entry point.

    uv run python -m app.cli research --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --resume C:\\path\\cv.pdf

    uv run python -m app.cli plan --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --minutes 30

    uv run python -m app.cli interview --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --minutes 30

    uv run python -m app.cli interview --continue <session id>
    uv run python -m app.cli sessions
    uv run python -m app.cli show <session id>
    uv run python -m app.cli grade <session id>
    uv run python -m app.cli debrief <session id>
    uv run python -m app.cli contest <session id>
    uv run python -m app.cli calibration build
    uv run python -m app.cli calibration import docs\\calibration\\scores_judge1.csv
    uv run python -m app.cli evals run
    uv run python -m app.cli web
    uv run python -m app.cli evals compare
    uv run python -m app.cli sync
    uv run python -m app.cli delete-my-data
    uv run python -m app.cli stories build --resume C:\\path\\cv.pdf
    uv run python -m app.cli stories review
    uv run python -m app.cli stories search "Tell me about a launch you led"

research prints the company brief. plan prints the brief status and the
round plan. interview prints the plan, runs the whole round in the
terminal and saves it after every answer: to Supabase, plus a local JSON
copy. If Supabase is down the copy waits for sync. sessions, show and
delete-my-data only ever touch your own user id (LOCAL_USER_ID).
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

from pydantic import ValidationError

from app.planning.planner import ResumeRequiredError, RoundPlan, format_plan, plan_round
from app.research.brief import CompanyBrief, build_brief, format_brief
from app.session.setup import RoundType, SessionSetup
from app.settings import load_settings


def _print_setup(setup: SessionSetup, say=print) -> None:
    say(f"Session {setup.session_id}")
    say(f"  Candidate:  {setup.candidate_name}")
    say(f"  Role:       {setup.target_role} ({setup.seniority}) at {setup.company}")
    say(f"  Questions:  {setup.role_id} set")
    if setup.role_note:
        say(f"  Note:       {setup.role_note}")
    say(f"  Round:      {setup.round_type.label}, {setup.length_minutes} minutes")
    if setup.has_resume:
        say(f"  Resume:     loaded from {setup.resume_source}, {len(setup.resume_text)} characters")
    else:
        say("  Resume:     none")
    if setup.resume_warning:
        say(f"  Warning:    {setup.resume_warning}")
    if setup.has_jd:
        say(f"  Job post:   {len(setup.job_description)} characters")
    if setup.jd_warning:
        say(f"  Warning:    {setup.jd_warning}")
    if setup.difficulty == "tough":
        say("  Difficulty: tough")
    if setup.practice_test:
        say("  Practice test: saved, but not counted in your skill levels or memory")


def _setup_from(args: argparse.Namespace) -> SessionSetup | None:
    try:
        return SessionSetup.from_inputs(
            candidate_name=args.name,
            resume=args.resume,
            target_role=args.role,
            company=args.company,
            round_type=args.round,
            seniority=args.seniority,
            length_minutes=args.minutes,
            practice_test=getattr(args, "practice_test", False),
            job_description=getattr(args, "jd", None),
            difficulty="tough" if getattr(args, "tough", False) else "standard",
        )
    except ValidationError as exc:
        print("Setup is not valid:")
        for err in exc.errors():
            field = ".".join(str(p) for p in err["loc"])
            msg = err["msg"].removeprefix("Value error, ")
            print(f"  {field}: {msg}" if field else f"  {msg}")
        return None


def _research(setup: SessionSetup, args: argparse.Namespace, say=print) -> CompanyBrief:
    say("Researching..." if args.refresh else "Researching (using the cache where possible)...")
    brief = build_brief(setup.company, setup.target_role, refresh=args.refresh, official_site=args.official_site)
    parts = {"Company facts": brief.company_part, "Role facts": brief.role_part}
    for label, part in parts.items():
        where = "cache" if part.from_cache else f"{part.searches} search(es)"
        by = f", written by {part.written_by}" if part.written_by else ""
        say(f"  {label}: {part.status} from {where}{by}")
    say(f"  Searches used this run: {brief.searches_used} of 5")
    return brief


def cmd_research(args: argparse.Namespace) -> int:
    setup = _setup_from(args)
    if setup is None:
        return 2
    _print_setup(setup)
    print()
    brief = _research(setup, args)
    print()
    print(format_brief(brief))
    return 0


def _brief_for(setup: SessionSetup, args: argparse.Namespace, say=print) -> CompanyBrief | None:
    if setup.round_type in (RoundType.EXPERIENCE, RoundType.SCREENING):
        # These rounds are built from the resume and fixed openers. No company
        # facts go into them, so no searches are spent.
        say("Research skipped: this round does not use company facts.")
        return None
    brief = _research(setup, args, say)
    trusted = sum(1 for f in brief.facts if f.source_label != "unverified")
    say(f"  Brief facts: {trusted} usable in questions, {len(brief.facts) - trusted} background only")
    return brief


MEMORY_OFFLINE = "Memory is unavailable ({reason}), so this round is planned without your past sessions."


def _load_memory(setup: SessionSetup, say=print) -> dict | None:
    """What the planner knows from your past sessions, or None (with one line) when Supabase is down."""
    from app.memory.memory import load_memory
    from app.storage.supabase_store import StoreError

    if setup.round_type in (RoundType.EXPERIENCE, RoundType.SCREENING):
        return None  # built from the resume and openers, so memory does not change them
    try:
        store, user_id = _store_and_user()
        memory = load_memory(store, user_id, setup.company)
    except StoreError as exc:
        say(MEMORY_OFFLINE.format(reason=exc))
        return None
    say("Memory for the planner:\n  " + memory["text"].replace("\n", "\n  "))
    return memory


def _refresh_skills(quiet: bool = False, say=print) -> None:
    """Rebuild skill levels from the last sessions in Supabase. A failure only prints a line."""
    from app.memory.memory import refresh_skills
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        levels = refresh_skills(store, user_id)
    except StoreError as exc:
        say(f"  Skills: not updated ({exc}). They update at the next sync.")
        return
    if not quiet:
        say(f"  Skills: updated from your graded sessions ({len(levels)} of 5 with data).")


def cmd_plan(args: argparse.Namespace) -> int:
    setup = _setup_from(args)
    if setup is None:
        return 2
    _print_setup(setup)
    print()
    brief = _brief_for(setup, args)
    print()
    memory = _load_memory(setup)
    print("Planning the round...")
    try:
        plan = plan_round(setup, brief, memory=memory)
    except ResumeRequiredError as exc:
        print(str(exc))
        return 2
    print()
    print(format_plan(plan))
    return 0


SESSIONS_DB = Path(__file__).resolve().parents[1] / ".cache" / "sessions.sqlite"  # gitignored
SETUP_FIELDS = ("name", "company", "role", "round", "seniority")


PASTE_SETTLE_SECONDS = 0.05  # time for the rest of a paste to reach the terminal


def _lines_waiting() -> bool:
    """True when more typed or pasted text is already sitting in the terminal."""
    import time

    time.sleep(PASTE_SETTLE_SECONDS)
    if os.name == "nt":
        import msvcrt

        return msvcrt.kbhit()
    import select

    return bool(select.select([sys.stdin], [], [], 0)[0])


CUT_OFF_CHARS = 800  # a longer answer that stops mid-sentence may have been cut off on the way in
CUT_OFF_WARNING = ("  (Your answer stops mid-sentence after {n} characters, so part of it may not have come through. "
                   "Paste the rest and finish with an empty line, or press Enter to keep it as it is.)")
ANSWER_HELP = "Finish each answer with an empty line (press Enter twice). /quit saves and stops."


def looks_cut_off(text: str) -> bool:
    """A long answer that ends without closing punctuation, like "... my team"."""
    text = text.rstrip()
    return len(text) >= CUT_OFF_CHARS and text[-1] not in ".!?)\"'’”"


def _read_block(first: str, read_line, more_waiting) -> list[str]:
    """Lines up to the empty line that ends the answer.

    Lines already waiting (a paste) are always taken, so blank lines between
    pasted paragraphs never end the answer early. Only an empty line typed
    with nothing else waiting does.
    """
    lines = [first]
    while True:
        while more_waiting():
            lines.append(read_line(""))
        if not lines[-1].strip():
            return lines
        lines.append(read_line(""))


def read_answer(prompt: str, *, read_line=input, more_waiting=_lines_waiting, interactive=None,
                warn=print) -> str:
    """One answer from the terminal.

    In a terminal an answer ends with an empty line, so it can have several
    lines and paragraphs, typed or pasted. Commands like /quit end at once.
    If a long answer stops mid-sentence, a note says it may have been cut
    off and you can paste the rest. Piped input (scripts, tests) stays one
    line per answer.
    """
    first = read_line(prompt)
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        return first
    if first.strip().startswith("/"):
        return first.strip()
    answer = "\n".join(_read_block(first, read_line, more_waiting)).strip()
    if looks_cut_off(answer):
        warn(CUT_OFF_WARNING.format(n=len(answer)))
        more = "\n".join(_read_block(read_line(""), read_line, more_waiting)).strip()
        if more:
            answer = f"{answer} {more}"
    return answer


def _make_saver():
    from app.storage.sessions import SessionSaver
    from app.storage.supabase_store import SupabaseStore, StoreError, local_user_id

    try:
        user_id = local_user_id()
    except StoreError as exc:
        print(f"WARNING: {exc}. Sessions are saved locally only.")
        user_id = ""

    def factory():
        if not user_id:
            raise StoreError("LOCAL_USER_ID is empty in .env")
        return SupabaseStore()

    return SessionSaver(factory, user_id)


def finish_session(values: dict, saver, say=print, on_graded=None) -> bool:
    """The end of a finished interview, the same for the CLI and the web page.

    Saves it, adds story suggestions, prints the summary and, once it is in
    Supabase, grades it and prints the debrief. Returns True when it was graded.
    """
    from app.interview.transcript import format_summary

    session_id = values["session_id"]
    path, synced = saver.save(values, final=True)
    suggestions, used, why_not = (_story_suggestions(values) if synced
                                  else ([], [], "the session is not in Supabase yet"))
    if suggestions or used:
        from app.interview.transcript import counts

        values["story_suggestions"] = suggestions
        values["summary"] = {**counts(values), "stories_used": used}
        path, synced = saver.save(values, final=True)
    say()
    say(format_summary(values, path))
    if not suggestions:
        say(f"  No story suggestions: {why_not or 'none found'}.")
    say("  Supabase: saved" if synced else "  Supabase: not saved yet. Run:  uv run python -m app.cli sync")
    if synced:
        say("\nGrading your answers (one call per question)...")
        return _grade_and_show(values, suggestions, why_not, say=say, on_graded=on_graded) == 0
    say(f"  Grading waits until it is in Supabase. After sync run:  uv run python -m app.cli grade {session_id}")
    return False


class _Conversation:
    """Prints the session as it happens, feeds answers back into the graph and saves after each one."""

    def __init__(self, graph, config: dict, show_triage: bool, saver=None):
        self.graph, self.config, self.show_triage = graph, config, show_triage
        self.saver = saver or _make_saver()
        self.printed = 0
        self.notes_printed = 0
        self.plan_printed = False

    def show(self, values: dict) -> None:
        for note in values.get("notes", [])[self.notes_printed:]:
            print(f"\n{note}")
        self.notes_printed = len(values.get("notes", []))
        if values.get("plan") and not self.plan_printed:
            print()
            print(format_plan(RoundPlan.model_validate(values["plan"])))
            print("\n" + "-" * 60 + f"\n{ANSWER_HELP} Continue later with --continue.")
            self.plan_printed = True
        for turn in values.get("transcript", [])[self.printed:]:
            if turn["speaker"] == "interviewer":
                print(f"\nInterviewer: {turn['text']}")
            elif self.show_triage and turn.get("triage"):
                t = turn["triage"]
                missing = f" Missing: {'; '.join(t['missing'])}." if t.get("missing") else ""
                print(f"  [triage] {t['label']} ({t['by']}): {t['reason']}{missing}")
        self.printed = len(values.get("transcript", []))

    def run(self, payload: dict | None) -> int:
        from langgraph.types import Command

        from app.interview.graph import pending_interrupt
        from app.interview.transcript import format_summary

        session_id = self.config["configurable"]["thread_id"]
        while True:
            values = self.graph.get_state(self.config).values
            self.show(values)
            if payload is None:
                break
            if values.get("transcript"):
                self.saver.save(values)
            if payload.get("type") == "confirm_company":
                print(f"\n{payload['prompt']}")
            try:
                answer = read_answer("\nYou: " if payload.get("type") != "confirm_company" else "> ")
            except (EOFError, KeyboardInterrupt):
                answer = "/quit"
            if answer.strip().lower() in ("/quit", "/exit"):
                _, synced = self.saver.save(self.graph.get_state(self.config).values, final=True)
                where = "Saved to Supabase and locally" if synced else "Saved locally only (run sync later)"
                print(f"\n{where}. Continue later with:  uv run python -m app.cli interview --continue {session_id}")
                return 0
            payload = pending_interrupt(self.graph.invoke(Command(resume=answer), self.config))
        finish_session(dict(self.graph.get_state(self.config).values), self.saver)
        return 0


def cmd_interview(args: argparse.Namespace) -> int:
    from app.interview.graph import Deps, build_graph, initial_state, pending_interrupt, run_config, sqlite_checkpointer

    graph = build_graph(Deps(), sqlite_checkpointer(SESSIONS_DB))

    if args.continue_session:
        config = run_config(args.continue_session)
        snap = graph.get_state(config)
        if not snap.values:
            print(f"No saved session with id {args.continue_session}.")
            return 2
        convo = _Conversation(graph, config, args.show_triage)
        waiting = [i.value for task in snap.tasks for i in task.interrupts]
        if not waiting:
            print("That session has already finished.")
            return 0
        print(f"Continuing session {args.continue_session}. Last few turns:")
        convo.plan_printed = True
        convo.notes_printed = len(snap.values.get("notes", []))
        convo.printed = max(0, len(snap.values.get("transcript", [])) - 3)
        return convo.run(waiting[0])

    missing = [f"--{f}" for f in SETUP_FIELDS if not getattr(args, f)]
    if missing:
        print(f"Missing {', '.join(missing)}. Pass them, or --continue <session id> to pick up a saved session.")
        return 2
    setup = _setup_from(args)
    if setup is None:
        return 2
    _print_setup(setup)
    print()
    brief = _brief_for(setup, args)
    memory = _load_memory(setup)
    print("\nPlanning the round...")
    config = run_config(setup.session_id)
    convo = _Conversation(graph, config, args.show_triage)
    return convo.run(pending_interrupt(graph.invoke(initial_state(setup, brief, memory), config)))


# --- stored sessions ---------------------------------------------------------------------


def _store_and_user():
    from app.storage.supabase_store import SupabaseStore, local_user_id

    return SupabaseStore(), local_user_id()


def _load_local_values(session_id: str) -> dict | None:
    """The full saved state of a session from the local session database, if it is there."""
    if not SESSIONS_DB.exists():
        return None
    from app.interview.graph import Deps, build_graph, run_config, sqlite_checkpointer

    values = build_graph(Deps(), sqlite_checkpointer(SESSIONS_DB)).get_state(run_config(session_id)).values
    return dict(values) if values else None


def _local_docs() -> list[dict]:
    import json

    from app.interview.transcript import TRANSCRIPT_DIR

    if not TRANSCRIPT_DIR.exists():
        return []
    return [json.loads(p.read_text(encoding="utf-8")) for p in TRANSCRIPT_DIR.glob("*.json")]


def _answered(summary: dict | None) -> str:
    s = summary or {}
    return f"{s.get('answered', 0)} of {s.get('questions', 0)} answered"


def cmd_sessions(args: argparse.Namespace) -> int:
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        rows = store.select("sessions", user_id, order="started_at.desc", limit=args.limit)
        print(f"Your sessions in Supabase ({len(rows)}):")
        items = [(r["started_at"], r["session_id"], r["company"], r["round_type"],
                  r["status"] + (", test" if r.get("is_test") else ""), r["summary"]) for r in rows]
    except StoreError as exc:
        print(f"Supabase is unreachable ({exc}). Showing the local copies instead.")
        docs = sorted(_local_docs(), key=lambda d: (d.get("transcript") or [{}])[0].get("timestamp", ""), reverse=True)
        items = [((d.get("transcript") or [{}])[0].get("timestamp", ""), d["session_id"], d["setup"]["company"],
                  d["setup"]["round_type"], d.get("status"), d.get("summary")) for d in docs[:args.limit]]
    for started, sid, company, round_type, status, summary in items:
        print(f"  {(started or '')[:16].replace('T', ' ')}  {sid}  {company}, {round_type}, {status}, {_answered(summary)}")
    if not items:
        print("  (none yet)")
    return 0


def _print_session(session: dict, turns: list[dict]) -> None:
    print(f"Session {session['session_id']}")
    print(f"  {session['candidate_name']}: {session['target_role']} ({session['seniority']}) at {session['company']}")
    print(f"  {session['round_type']}, {session['length_minutes']} minutes, status {session['status']}, "
          f"{_answered(session.get('summary'))}")
    for t in turns:
        who = "Interviewer" if t["speaker"] == "interviewer" else "You"
        print(f"\n[{t['turn_id']}] {who}: {t['text']}")
        if t.get("triage_label"):
            missing = f" Missing: {'; '.join(t['triage_missing'])}." if t.get("triage_missing") else ""
            print(f"      [triage] {t['triage_label']}: {t.get('triage_reason') or ''}{missing}")


def cmd_show(args: argparse.Namespace) -> int:
    from app.storage.rows import turn_rows
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        rows = store.select("sessions", user_id, eq={"session_id": args.session_id})
        if rows:
            turns = store.select("turns", user_id, eq={"session_id": args.session_id}, order="turn_id.asc")
            _print_session(rows[0], turns)
            return 0
        print("Not in Supabase. Looking at the local copies...")
    except StoreError as exc:
        print(f"Supabase is unreachable ({exc}). Looking at the local copies...")
    for d in _local_docs():
        if d["session_id"] == args.session_id:
            session = {**d["setup"], "session_id": d["session_id"], "status": d.get("status"), "summary": d.get("summary")}
            _print_session(session, turn_rows("", d))
            return 0
    print(f"No session with id {args.session_id}.")
    return 2


def _level_line(v: dict | None) -> str:
    if not v:
        return "no data"
    return f"level {v['level']}  (average {v['average']:.1f} from {v['scores']} checked score(s))"


def _print_levels(title: str, levels: dict) -> None:
    from app.memory.skills import DIMENSIONS

    print(title)
    for d, label in DIMENSIONS.items():
        print(f"  {label:24} {_level_line(levels.get(d))}")


def cmd_mark_test(args: argparse.Namespace) -> int:
    """Flag a past session as a practice test (or, with --undo, as real again), then rebuild skill levels."""
    import json

    from app.interview.transcript import TRANSCRIPT_DIR
    from app.memory.memory import refresh_skills, stored_levels
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        found = store.select("sessions", user_id, eq={"session_id": args.session_id},
                             columns="session_id,company,round_type,is_test")
        if not found:
            print(f"No session {args.session_id} in Supabase for you.")
            return 2
        before = stored_levels(store, user_id)
        store.update("sessions", user_id, {"session_id": args.session_id}, {"is_test": not args.undo})
        after = refresh_skills(store, user_id)
    except StoreError as exc:
        print(f"Cannot mark it: {exc}. Nothing was changed.")
        return 1
    local = TRANSCRIPT_DIR / f"{args.session_id}.json"
    if local.exists():
        doc = json.loads(local.read_text(encoding="utf-8"))
        doc["setup"]["practice_test"] = not args.undo
        local.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    s = found[0]
    if args.undo:
        print(f"Marked {args.session_id} ({s['company']}, {s['round_type']}) as a real session again.")
        print("It counts in skill levels and memory.\n")
    else:
        print(f"Marked {args.session_id} ({s['company']}, {s['round_type']}) as a practice test.")
        print("It stays in your sessions but no longer counts in skill levels or memory.\n")
    _print_levels("Skill levels before:", before)
    print()
    _print_levels("Skill levels after:", after)
    return 0


def cmd_sync(args: argparse.Namespace) -> int:
    from app.storage.sessions import sync_unsynced, unsynced
    from app.storage.supabase_store import StoreError

    waiting = unsynced()
    if not waiting:
        print("Nothing to sync: every local session is already in Supabase.")
        return 0
    print(f"{len(waiting)} local session(s) not in Supabase yet. Uploading...")
    try:
        store, user_id = _store_and_user()
    except StoreError as exc:
        print(f"Cannot sync: {exc}.")
        return 1
    done, error = sync_unsynced(store, user_id, load_values=_load_local_values)
    for sid in done:
        print(f"  uploaded {sid}")
    if done:
        _refresh_skills()
    if error:
        print(f"Stopped: {error}. {len(waiting) - len(done)} session(s) still waiting; run sync again later.")
        return 1
    print("All synced.")
    return 0


def cmd_delete_my_data(args: argparse.Namespace, read_line=input) -> int:
    from app.interview.transcript import TRANSCRIPT_DIR
    from app.storage.sessions import delete_my_data, local_files, remote_counts
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        counts = remote_counts(store, user_id)
    except StoreError as exc:
        print(f"Cannot reach Supabase ({exc}), so nothing was deleted. Try again when it is back.")
        return 1
    files = local_files(TRANSCRIPT_DIR, SESSIONS_DB)
    print("This permanently deletes everything stored for you:")
    print("  Supabase: " + ", ".join(f"{n} {table}" for table, n in counts.items()))
    print(f"  This computer: {len(files)} file(s) (saved transcripts and the session database)")
    print("It cannot be undone.")
    if read_line("Type delete to confirm: ").strip().lower() != "delete":
        print("Nothing was deleted.")
        return 0
    try:
        removed = delete_my_data(store, user_id, TRANSCRIPT_DIR, SESSIONS_DB)
    except StoreError as exc:
        print(f"Supabase failed ({exc}), so nothing was deleted. Try again later.")
        return 1
    print(f"Deleted your rows in Supabase and {len(removed)} local file(s).")
    return 0


# --- memory --------------------------------------------------------------------------------


def cmd_memory(args: argparse.Namespace) -> int:
    from app.memory.memory import build_memory, recent_sessions, stored_levels, stories_used
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        sessions = recent_sessions(store, user_id)
        levels = stored_levels(store, user_id)
    except StoreError as exc:
        print(f"Cannot read memory: {exc}.")
        return 1
    _print_levels("Skill levels (1 to 5, from the grader's checked scores in your last real sessions):", levels)
    if not levels:
        print("  none yet: grade a session first")
    print("\nStories used, by company:")
    companies = list(dict.fromkeys(s.get("company") or "" for s in sessions))
    any_used = False
    for company in companies:
        titles = stories_used(sessions, company)
        if titles:
            any_used = True
            print(f"  {company}: " + "; ".join(titles))
    if not any_used:
        print("  none yet")
    print("\nLast sessions:")
    for s in sessions[:5]:
        print(f"  {(s.get('started_at') or '')[:16].replace('T', ' ')}  {s.get('company')}, "
              f"{s.get('round_type')}, {s.get('status')}, {_answered(s.get('summary'))}")
    if not sessions:
        print("  none yet")
    company = args.company or (sessions[0].get("company") if sessions else "the company")
    memory = build_memory(sessions, levels, company)
    print(f"\nWhat the planner would read for {company} ({len(memory['text'].split())} words):")
    print("  " + memory["text"].replace("\n", "\n  "))
    if memory["avoid_ids"]:
        print("Not asked again (from your last 3 sessions): " + ", ".join(memory["avoid_ids"]))
    return 0


# --- grading ---------------------------------------------------------------------------------


def _grade_and_show(values: dict, suggestions: list | None = None, why_not: str | None = None,
                    suggestions_known: bool = True, say=print, on_graded=None) -> int:
    """Grade a session, save scores and debrief, print the debrief and refresh skills."""
    from app.grading.debrief import format_debrief
    from app.grading.grader import GradeFailed
    from app.grading.run import grade_and_save
    from app.storage.supabase_store import StoreError

    if not suggestions_known:
        suggestions, _, why_not = _story_suggestions(values)
    try:
        bank = _bank()
    except Exception:  # noqa: BLE001  the debrief says the bank could not be read
        bank = None
    try:
        store, user_id = _store_and_user()
        grades, debrief = grade_and_save(store, user_id, values, bank=bank, suggestions=suggestions,
                                         suggestions_reason=why_not)
    except GradeFailed as exc:
        say(f"  Grading failed ({exc}). Nothing was saved. Try later with:  "
              f"uv run python -m app.cli grade {values['session_id']}")
        return 1
    except StoreError as exc:
        say(f"  Grades not saved: {exc}. Try later with:  uv run python -m app.cli grade {values['session_id']}")
        return 1
    if on_graded:
        on_graded(debrief, grades)
    say()
    say(format_debrief(debrief, grades))
    test = bool((values.get("setup") or {}).get("practice_test") or values.get("is_test"))
    if test:
        say("\n  This is a practice test: graded, but it never counts in your skills.")
    _refresh_skills(say=say)
    return 0


def cmd_grade(args: argparse.Namespace) -> int:
    """Grade a past session (again). Old scores for it are replaced, never added twice."""
    from app.memory.memory import load_session
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        values = load_session(store, user_id, args.session_id)
    except StoreError as exc:
        print(f"Cannot read the session: {exc}.")
        return 1
    if values is None:
        print(f"No session {args.session_id} in Supabase for you. If it was saved offline, run sync first.")
        return 2
    print(f"Grading {args.session_id} ({values['company']}, {values['round_type']}), one call per question...")
    return _grade_and_show(values, suggestions_known=False)


def cmd_debrief(args: argparse.Namespace) -> int:
    from app.grading.debrief import format_debrief
    from app.grading.run import grades_from_rows
    from app.memory.memory import load_session
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        values = load_session(store, user_id, args.session_id)
    except StoreError as exc:
        print(f"Cannot read the session: {exc}.")
        return 1
    if values is None:
        print(f"No session {args.session_id} in Supabase for you.")
        return 2
    if not values.get("debrief"):
        print(f"Session {args.session_id} is not graded yet. Run:  uv run python -m app.cli grade {args.session_id}")
        return 2
    print(f"Session {args.session_id}: {values['company']}, {values['round_type']}"
          + (", practice test" if values.get("is_test") else ""))
    print(format_debrief(values["debrief"], grades_from_rows(values["grades"], values)))
    return 0


def cmd_contest(args: argparse.Namespace, read_line=input) -> int:
    """Dispute one score with a reason. It is saved and flagged for the step 3.2 eval set."""
    import uuid

    from app.memory.memory import load_session
    from app.memory.skills import DIMENSIONS
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        values = load_session(store, user_id, args.session_id)
    except StoreError as exc:
        print(f"Cannot read the session: {exc}.")
        return 1
    if values is None or not values.get("grades"):
        print(f"No graded session {args.session_id} for you. Grade it first.")
        return 2
    position = {r["question_id"]: r["position"] for r in values["questions"]}
    order = list(DIMENSIONS)
    rows = sorted(values["grades"], key=lambda g: (position.get(g["question_id"], 99), order.index(g["dimension"])))
    print(f"Scores in {args.session_id}:")
    for n, g in enumerate(rows, 1):
        quote = f' "{g["quote"]}" ({g["turn_id"]})' if g.get("quote") else " (no checked quote)"
        print(f"  {n:2}. Q{position.get(g['question_id'], '?')} {DIMENSIONS[g['dimension']]}: {g['score']} of 5. "
              f"{g.get('reason') or ''}{quote}")
    pick = read_line("Which score do you dispute? Number, or empty to stop: ").strip()
    if not pick:
        print("Nothing saved.")
        return 0
    if not pick.isdigit() or not 1 <= int(pick) <= len(rows):
        print(f"Pick a number from 1 to {len(rows)}. Nothing saved.")
        return 2
    g = rows[int(pick) - 1]
    reason = read_line("Why is it wrong? ").strip()
    if not reason:
        print("A reason is needed. Nothing saved.")
        return 2
    mine = read_line("What score would you give, 1 to 5? (empty to skip) ").strip()
    my_score = int(mine) if mine in ("1", "2", "3", "4", "5") else None
    try:
        store.upsert("contests", [{
            "contest_id": str(uuid.uuid4()), "user_id": user_id, "session_id": args.session_id,
            "question_id": g["question_id"], "dimension": g["dimension"], "score": g["score"], "quote": g.get("quote"),
            "turn_id": g.get("turn_id"), "reason": reason, "my_score": my_score, "for_eval": True}])
    except StoreError as exc:
        print(f"Not saved: {exc}.")
        return 1
    print("Saved. It is flagged for the grader eval set (step 3.2). The score itself is not changed.")
    return 0


# --- human calibration (step 3.2) ----------------------------------------------------------


def _kit_dir(args: argparse.Namespace) -> Path:
    from app.calibration.kit import KIT_DIR

    return Path(args.folder) if getattr(args, "folder", None) else KIT_DIR


def cmd_calibration_build(args: argparse.Namespace) -> int:
    """Pick about 20 answers from all your sessions (practice tests too), fill up with synthetic ones, export."""
    from app.calibration.kit import KitError, bank_texts, export, pick, save
    from app.memory.memory import load_session
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        ids = [r["session_id"] for r in store.select("sessions", user_id, columns="session_id")]
        sessions = [v for sid in ids if (v := load_session(store, user_id, sid))]
        items = pick(sessions, bank_texts())
        save(store, user_id, items, force=args.force)
    except KitError as exc:
        print(f"Not built: {exc}.")
        return 2
    except StoreError as exc:
        print(f"Not built: {exc}.")
        return 1
    real = sum(1 for it in items if not it["synthetic"])
    print(f"Calibration set saved: {len(items)} answers, {real} of yours from {len(sessions)} session(s) "
          f"and {len(items) - real} written to fill the range. Which is which stays in Supabase only.")
    for path in export(items, _kit_dir(args)):
        print(f"  wrote {path}")
    return 0


def cmd_calibration_export(args: argparse.Namespace) -> int:
    """Write the files again from the saved set, same ids and order."""
    from app.calibration.kit import export, load
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        items = load(store, user_id)
    except StoreError as exc:
        print(f"Cannot read the set: {exc}.")
        return 1
    if not items:
        print("There is no calibration set yet. Run:  uv run python -m app.cli calibration build")
        return 2
    for path in export(items, _kit_dir(args)):
        print(f"  wrote {path}")
    return 0


def cmd_calibration_import(args: argparse.Namespace) -> int:
    """Read filled score sheets back in. A sheet with any problem is not imported at all."""
    from app.calibration.kit import KitError, import_sheet
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
    except StoreError as exc:
        print(f"Cannot import: {exc}.")
        return 1
    code = 0
    for f in args.files:
        path = Path(f)
        if not path.exists():
            print(f"{f}: no such file.")
            code = 2
            continue
        try:
            done = import_sheet(store, user_id, path, judge=args.judge)
        except KitError as exc:
            print(str(exc))
            code = 2
            continue
        except StoreError as exc:
            print(f"{path.name}: not saved ({exc}).")
            code = 1
            continue
        line = f"{path.name}: {done['judge']} scored {done['scored']} of {done['total']} answers"
        print(line + (f"; not scored yet: {', '.join(done['blank'])}" if done["blank"] else ". All done."))
    return code


def cmd_calibration_status(args: argparse.Namespace) -> int:
    from app.calibration.kit import status
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        st = status(store, user_id)
    except StoreError as exc:
        print(f"Cannot read: {exc}.")
        return 1
    if not st["answers"]:
        print("There is no calibration set yet. Run:  uv run python -m app.cli calibration build")
        return 0
    print(f"Calibration set: {st['answers']} answers ({st['real']} yours, {st['answers'] - st['real']} written to "
          "fill the range).")
    if not st["judges"]:
        print("  No scores imported yet.")
    for judge, j in st["judges"].items():
        print(f"  {judge}: {j['scored']} of {st['answers']} scored"
              + (f", missing {', '.join(j['missing'])}" if j["missing"] else ""))
    return 0


# --- evals (step 3.3) ----------------------------------------------------------------------


def _eval_chats():
    """The real models for an eval run. Tests swap this for fakes."""
    from app.models import get_chat

    return {"triage": lambda: get_chat("triage", json_mode=True), "interviewer": lambda: get_chat("interviewer"),
            "judge": lambda: get_chat("eval_judge", json_mode=True), "grader": lambda: get_chat("grader", json_mode=True)}


def cmd_evals_run(args: argparse.Namespace) -> int:
    """Run the evals against the real models, save the run, print a summary and compare with the last run."""
    from datetime import datetime, timezone

    from app.evals import runner
    from app.storage.supabase_store import StoreError

    parts = [args.only] if args.only else list(runner.PARTS)
    if parts == ["tone"]:
        parts = ["follow_up", "tone"]  # tone is read from the follow-ups
    chats = _eval_chats()
    previous = runner.list_runs()
    run = runner.new_run(parts)

    def progress(label):
        print(f"  {label}", end="\r", flush=True)

    with runner.no_tracing():
        if "triage" in parts:
            print(f"Triage: {len(runner.load_cases('triage')['cases'])} answers...")
            run["parts"]["triage"] = runner.run_triage(chats["triage"], progress=progress)
        if "follow_up" in parts:
            print("Follow-ups: 20 answers, each judged...")
            run["parts"]["follow_up"] = runner.run_follow_up(chats["interviewer"], chats["judge"], progress=progress)
            if "tone" in parts:
                run["parts"]["tone"] = runner.tone_from(run["parts"]["follow_up"])
        if "judge_check" in parts:
            print("Judge check: fixed lines...")
            run["parts"]["judge_check"] = runner.run_judge_check(chats["judge"], progress=progress)
        if "contests" in parts:
            print("Contested scores...")
            try:
                store, user_id = _store_and_user()
                run["parts"]["contests"] = runner.run_contests(store, user_id, chats["grader"], progress=progress)
            except StoreError as exc:
                print(f"  Skipped, cannot read Supabase: {exc}.")
    run["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = runner.save_run(run)
    print()
    print(runner.summary_text(run))
    print(f"Saved: {path}")
    spot = runner.write_spotcheck(run)
    if spot:
        print(f"Spot check: mark the 5 follow-ups in {spot} (yes or no in both your_ columns), then run:")
        print(f"  uv run python -m app.cli evals spotcheck {spot}")
    if previous:
        text, blocked = runner.compare(runner.load_run(previous[-1]), run)
        print()
        print(text)
        return 3 if blocked else 0
    return 0


def cmd_evals_runs(args: argparse.Namespace) -> int:
    from app.evals import runner

    ids = runner.list_runs()
    if not ids:
        print("No eval runs yet. Run:  uv run python -m app.cli evals run")
        return 0
    for run_id in ids:
        run = runner.load_run(run_id)
        sc = ", ".join(f"{runner.PART_NAMES[k].split(' (')[0]} {runner._fmt(v)}" for k, v in runner.scores(run).items())
        print(f"  {run_id}  {sc}")
    return 0


def cmd_evals_show(args: argparse.Namespace) -> int:
    from app.evals import runner

    ids = runner.list_runs()
    run_id = args.run_id or (ids[-1] if ids else None)
    try:
        run = runner.load_run(run_id) if run_id else None
    except FileNotFoundError as exc:
        print(f"{exc}.")
        return 2
    if run is None:
        print("No eval runs yet.")
        return 0
    print(runner.summary_text(run))
    if run.get("spot_check"):
        sc = run["spot_check"]
        print(f"  Spot check: you agreed with the judge on {sc['agreed']} of {sc['marks']} marks ({runner._fmt(sc['agreement'])})")
    return 0


def cmd_evals_compare(args: argparse.Namespace) -> int:
    """Before and after. With no ids, the last two runs."""
    from app.evals import runner

    ids = runner.list_runs()
    if args.before and args.after:
        pair = [args.before, args.after]
    elif len(ids) >= 2:
        pair = ids[-2:]
    else:
        print("Need two eval runs to compare.")
        return 2
    try:
        a, b = (runner.load_run(i) for i in pair)
    except FileNotFoundError as exc:
        print(f"{exc}.")
        return 2
    text, blocked = runner.compare(a, b)
    print(text)
    return 3 if blocked else 0


def cmd_evals_spotcheck(args: argparse.Namespace) -> int:
    """Read your hand marks back in and show how often you agree with the judge."""
    from app.evals import runner

    path = Path(args.file)
    try:
        run_id = runner.spotcheck_run_id(path)
        run = runner.load_run(run_id)
        result = runner.read_spotcheck(path, run)
    except (ValueError, FileNotFoundError) as exc:
        print(f"Not read: {exc}.")
        return 2
    run["spot_check"] = result
    runner.save_run(run)
    print(f"You agreed with the judge on {result['agreed']} of {result['marks']} marks "
          f"({runner._fmt(result['agreement'])}). Saved to run {run_id}.")
    for i in result["items"]:
        diff = [w for w, a, b in (("gap", i["you_targets_gap"], i["judge_targets_gap"]),
                                   ("one ask", i["you_one_ask"], i["judge_one_ask"])) if a != b]
        if diff:
            print(f"  {i['id']}: you and the judge differ on {' and '.join(diff)}")
    return 0


# --- the voice page (Phase 4) --------------------------------------------------------------


def cmd_web(args: argparse.Namespace) -> int:
    """Start the voice page on this computer only and open it in the browser."""
    import threading
    import webbrowser

    import uvicorn

    url = f"http://localhost:{args.port}/"
    print(f"Voice page: {url}  (Chrome or Edge; Ctrl+C here stops it)")
    if not args.no_browser:
        threading.Timer(1.5, webbrowser.open, args=(url,)).start()
    uvicorn.run("app.main:app", host="127.0.0.1", port=args.port, log_level="warning")
    return 0


# --- story bank -----------------------------------------------------------------------------


def _story_suggestions(values: dict) -> tuple[list[dict], list[dict], str | None]:
    """After the interview only. Returns (suggestions, stories used, why there are no suggestions)."""
    from app.stories.bank import StoryBank
    from app.stories.embed import EmbedError
    from app.storage.supabase_store import StoreError

    try:
        store, user_id = _store_and_user()
        bank = StoryBank(store, user_id)
        if not bank.stories("approved"):
            return [], [], "you have no approved stories yet (run: stories review)"
        suggestions, reason = bank.suggestions_with_reason(values)
        return suggestions, bank.used_stories(values), reason
    except StoreError as exc:
        return [], [], f"Supabase is unreachable ({exc})"
    except EmbedError as exc:
        return [], [], f"Ollama is unreachable, so stories could not be compared ({exc})"


def _bank():
    from app.stories.bank import StoryBank

    store, user_id = _store_and_user()
    return StoryBank(store, user_id)


def _print_story(s: dict, n: int | None = None) -> None:
    head = f"{n}. " if n is not None else ""
    flag = "  [looks like a copy of another story: merge or skip]" if s.get("duplicate_of") else ""
    print(f"\n{head}{s['title']}  ({s['status']}, from {', '.join(s['source_bullets'])}){flag}")
    print(f"   Job: {s.get('job_heading') or '-'}")
    for field in ("situation", "action", "result"):
        print(f"   {field.capitalize()}: {s.get(field) or '-'}")
    if s.get("metrics"):
        print(f"   Metrics: {'; '.join(s['metrics'])}")
    if s.get("tags"):
        print(f"   Tags: {', '.join(s['tags'])}")
    if s.get("needs_detail"):
        print(f"   Needs detail: {'; '.join(s['needs_detail'])}")
    if not s.get("embedding_model"):
        print("   (no embedding yet: run stories embed)")


def cmd_stories_build(args: argparse.Namespace) -> int:
    from app.session.setup import load_resume
    from app.storage.rows import resume_row
    from app.stories.extract import extract_stories

    resume = load_resume(args.resume)
    if not resume.text:
        print(f"No resume text: {resume.warning or 'pass --resume'}")
        return 2
    bank = _bank()
    bank.store.upsert("users", [{"user_id": bank.user_id}])
    row = resume_row(bank.user_id, {"resume_text": resume.text, "resume_source": resume.source})
    bank.store.upsert("resumes", [row])
    print("Writing draft stories from your resume...")
    drafts, notes = extract_stories(resume.text)
    for note in notes:
        print(f"  Note: {note}")
    if not drafts:
        print("No stories were drafted.")
        return 1
    counts = bank.save_drafts(drafts, row["resume_id"])
    print(f"Saved {counts['saved']} draft(s): {counts['flagged']} flagged as copies of existing stories, "
          f"{counts['not_embedded']} without an embedding (Ollama was not reachable; run stories embed).")
    for n, s in enumerate(bank.stories("draft"), 1):
        _print_story(s, n)
    print("\nNothing is used until you approve it:  uv run python -m app.cli stories review")
    return 0


REVIEW_HELP = "a = approve, e = edit a field, s = skip for now, d = delete, m = merge into the story it copies, q = quit"


def cmd_stories_review(args: argparse.Namespace, read_line=input) -> int:
    bank = _bank()
    drafts = bank.stories("draft")
    if not drafts:
        print("No draft stories to review.")
        return 0
    print(f"{len(drafts)} draft stories. {REVIEW_HELP}")
    for n, s in enumerate(drafts, 1):
        while True:
            _print_story(s, n)
            choice = read_line("   Your choice [a/e/s/d/m/q]: ").strip().lower()[:1]
            if choice == "a":
                original = bank.get(s["duplicate_of"]) if s.get("duplicate_of") else None
                if original is not None:
                    sure = read_line(f"   This looks like a copy of {original['title']}. Approve anyway? "
                                     "(y/n; m merges it instead) ").strip().lower()[:1]
                    if sure == "m":
                        bank.merge(s["story_id"])
                        print("   Merged into the existing story.")
                        break
                    if sure != "y":
                        print("   Not approved. Choose m to merge it into the original, or d to delete it.")
                        continue
                bank.approve(s["story_id"])
                print("   Approved.")
            elif choice == "e":
                field = read_line("   Field (title, situation, action, result, metrics, tags): ").strip().lower()
                text = read_line("   New text (for metrics or tags, separate with ;): ")
                try:
                    bank.edit(s["story_id"], field, text)
                except ValueError as exc:
                    print(f"   {exc}")
                s = bank.get(s["story_id"]) or s
                continue  # show it again, then choose
            elif choice == "d":
                bank.delete(s["story_id"])
                print("   Deleted.")
            elif choice == "m":
                try:
                    bank.merge(s["story_id"])
                    print("   Merged into the existing story.")
                except ValueError as exc:
                    print(f"   {exc}")
                    continue
            elif choice == "q":
                print("Stopped. The rest stay drafts.")
                return 0
            elif choice != "s":
                print(f"   {REVIEW_HELP}")
                continue
            break
    return 0


def cmd_stories_list(args: argparse.Namespace) -> int:
    bank = _bank()
    stories = bank.stories(None if args.all else "approved")
    print(f"{len(stories)} {'stories' if args.all else 'approved stories'}:")
    for n, s in enumerate(stories, 1):
        _print_story(s, n)
    return 0


def cmd_stories_search(args: argparse.Namespace) -> int:
    from app.stories.embed import EmbedError

    bank = _bank()
    try:
        results = bank.search(args.question, k=args.k, approved_only=not args.drafts)
    except EmbedError as exc:
        print(f"Cannot search: {exc}")
        return 1
    if args.drafts:
        print("UNAPPROVED DRAFTS: these stories are not reviewed yet and are never used in interviews.")
    label = "draft" if args.drafts else "approved"
    print(f"Top {len(results)} {label} stories for: {args.question}")
    for n, m in enumerate(results, 1):
        tag = "  [UNAPPROVED DRAFT]" if m["status"] != "approved" else ""
        print(f"  {n}. {m['similarity']:.3f}  {m['title']} ({', '.join(m['source_bullets'])}){tag}")
    if not results:
        print("  (none: approve stories in stories review first)" if not args.drafts else "  (none)")
    left = bank.not_embedded(None if args.drafts else "approved")
    if left:
        print(f"  {left} story(ies) have no embedding yet and were not searched. Run: stories embed")
    return 0


def cmd_stories_embed(args: argparse.Namespace) -> int:
    done, left = _bank().embed_missing()
    print(f"Embedded {done} story(ies)." + (f" {left} still waiting: is Ollama running?" if left else ""))
    return 0 if not left else 1


def _add_setup_args(p: argparse.ArgumentParser, required: bool = True) -> None:
    p.add_argument("--name", required=required, help="Candidate name")
    p.add_argument("--company", required=required)
    p.add_argument("--role", required=required, help="Target role, like 'Product Manager'")
    p.add_argument("--round", required=required,
                   help=", ".join(t.value for t in RoundType) + " (experience needs --resume)")
    p.add_argument("--seniority", required=required, help="Like 'PM' or 'Lead PM'")
    p.add_argument("--resume", default=None, help="Resume text, or a path to a .pdf, .txt or .md file")
    p.add_argument("--jd", default=None, help="The job description: text, or a path to a .pdf, .txt or .md file")
    p.add_argument("--tough", action="store_true", help="Harder questions first and one more follow-up each")
    p.add_argument("--minutes", type=int, default=30, help="Interview length (default 30)")
    p.add_argument("--refresh", action="store_true", help="Ignore the cache and search again")
    p.add_argument("--official-site", default=None, metavar="DOMAIN",
                   help="The company's own website, like razorpay.com. Overrides auto-detection.")


def main(argv: list[str] | None = None) -> int:
    # Web pages contain characters the old Windows console cannot print.
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    load_settings()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    # Show the token count of every model call, plus waits and skips.
    tokens = logging.getLogger("mock_interviewer.tokens")
    tokens.setLevel(logging.INFO)
    tokens.propagate = False
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter("  [tokens] %(message)s"))
    tokens.addHandler(handler)
    logging.getLogger("mock_interviewer.models").setLevel(logging.INFO)

    parser = argparse.ArgumentParser(prog="app.cli", description="Mock interviewer tools")
    sub = parser.add_subparsers(dest="command", required=True)

    r = sub.add_parser("research", help="Set up a session and print the company brief")
    _add_setup_args(r)
    r.set_defaults(func=cmd_research)

    p = sub.add_parser("plan", help="Set up a session, research the company and print the round plan")
    _add_setup_args(p)
    p.set_defaults(func=cmd_plan)

    i = sub.add_parser("interview", help="Run a full interview in the terminal")
    _add_setup_args(i, required=False)
    i.add_argument("--continue", dest="continue_session", default=None, metavar="SESSION_ID",
                   help="Pick up a saved session where it stopped (no other arguments needed)")
    i.add_argument("--show-triage", action="store_true",
                   help="After each answer, show how triage labelled it and why")
    i.add_argument("--practice-test", action="store_true",
                   help="Save the session but leave it out of your skill levels and memory")
    i.set_defaults(func=cmd_interview)

    s = sub.add_parser("sessions", help="List your past sessions")
    s.add_argument("--limit", type=int, default=20)
    s.set_defaults(func=cmd_sessions)

    sh = sub.add_parser("show", help="Print one session with every turn")
    sh.add_argument("session_id")
    sh.set_defaults(func=cmd_show)

    sy = sub.add_parser("sync", help="Upload sessions that were saved while Supabase was unreachable")
    sy.set_defaults(func=cmd_sync)

    st = sub.add_parser("stories", help="Your story bank: build from the resume, review, search")
    st_sub = st.add_subparsers(dest="stories_command", required=True)
    b = st_sub.add_parser("build", help="Draft stories from your resume (they wait for your review)")
    b.add_argument("--resume", required=True, help="Path to a .pdf, .txt or .md resume")
    b.set_defaults(func=cmd_stories_build)
    st_sub.add_parser("review", help="Approve, edit, skip, delete or merge draft stories").set_defaults(
        func=cmd_stories_review)
    li = st_sub.add_parser("list", help="Show your approved stories")
    li.add_argument("--all", action="store_true", help="Drafts too")
    li.set_defaults(func=cmd_stories_list)
    se = st_sub.add_parser("search", help="Your closest approved stories for a question")
    se.add_argument("question")
    se.add_argument("--k", type=int, default=3)
    se.add_argument("--drafts", action="store_true", help="Search unapproved drafts too (clearly labelled)")
    se.set_defaults(func=cmd_stories_search)
    st_sub.add_parser("embed", help="Embed stories saved while Ollama was down").set_defaults(func=cmd_stories_embed)

    gr = sub.add_parser("grade", help="Grade a past session and show its debrief (replaces old scores)")
    gr.add_argument("session_id")
    gr.set_defaults(func=cmd_grade)

    db = sub.add_parser("debrief", help="Show the saved debrief of a graded session")
    db.add_argument("session_id")
    db.set_defaults(func=cmd_debrief)

    ct = sub.add_parser("contest", help="Dispute a score with a reason (saved for the grader eval set)")
    ct.add_argument("session_id")
    ct.set_defaults(func=cmd_contest)

    cal = sub.add_parser("calibration", help="Human calibration kit for the grader (step 3.2)")
    cal_sub = cal.add_subparsers(dest="calibration_command", required=True)
    cb = cal_sub.add_parser("build", help="Pick about 20 answers and write the files for judges")
    cb.add_argument("--force", action="store_true", help="Rebuild even if judges have scored (deletes their scores)")
    cb.add_argument("--folder", default=None, help="Where to write the files (default docs/calibration)")
    cb.set_defaults(func=cmd_calibration_build)
    ce = cal_sub.add_parser("export", help="Write the files again from the saved set")
    ce.add_argument("--folder", default=None)
    ce.set_defaults(func=cmd_calibration_export)
    ci = cal_sub.add_parser("import", help="Read filled score sheets back in")
    ci.add_argument("files", nargs="+")
    ci.add_argument("--judge", default=None, help="Judge name, if the sheet has none")
    ci.set_defaults(func=cmd_calibration_import)
    cal_sub.add_parser("status", help="Who has scored what").set_defaults(func=cmd_calibration_status)

    ev = sub.add_parser("evals", help="Evals for triage, follow-ups and contested scores (step 3.3)")
    ev_sub = ev.add_subparsers(dest="evals_command", required=True)
    er = ev_sub.add_parser("run", help="Run the evals on the real models, save and compare with the last run")
    er.add_argument("--only", choices=["triage", "follow_up", "judge_check", "tone", "contests"], default=None)
    er.set_defaults(func=cmd_evals_run)
    ev_sub.add_parser("runs", help="List saved eval runs with their scores").set_defaults(func=cmd_evals_runs)
    es = ev_sub.add_parser("show", help="Show one run (default the last)")
    es.add_argument("run_id", nargs="?", default=None)
    es.set_defaults(func=cmd_evals_show)
    ec = ev_sub.add_parser("compare", help="Compare two runs (default the last two)")
    ec.add_argument("before", nargs="?", default=None)
    ec.add_argument("after", nargs="?", default=None)
    ec.set_defaults(func=cmd_evals_compare)
    esp = ev_sub.add_parser("spotcheck", help="Read your hand marks for a run's 5 follow-ups")
    esp.add_argument("file")
    esp.set_defaults(func=cmd_evals_spotcheck)

    wb = sub.add_parser("web", help="The voice page: speak your answers in Chrome or Edge")
    wb.add_argument("--port", type=int, default=8000)
    wb.add_argument("--no-browser", action="store_true", help="Do not open the browser")
    wb.set_defaults(func=cmd_web)

    mt = sub.add_parser("mark-test", help="Mark a past session as a practice test (left out of skills and memory)")
    mt.add_argument("session_id")
    mt.add_argument("--undo", action="store_true", help="Count the session as real again")
    mt.set_defaults(func=cmd_mark_test)

    m = sub.add_parser("memory", help="Your skill levels, stories used and what the planner remembers")
    m.add_argument("--company", default=None, help="Show the planner summary for this company")
    m.set_defaults(func=cmd_memory)

    d = sub.add_parser("delete-my-data", help="Delete everything stored for you, in Supabase and on this computer")
    d.set_defaults(func=cmd_delete_my_data)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
