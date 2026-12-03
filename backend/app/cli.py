"""Command line entry point.

    uv run python -m app.cli research --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --resume C:\\path\\cv.pdf

    uv run python -m app.cli plan --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --minutes 30

    uv run python -m app.cli interview --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --minutes 30

    uv run python -m app.cli interview --continue <session id>

research prints the company brief. plan prints the brief status and the
round plan. interview prints the plan, runs the whole round in the
terminal and saves the transcript as JSON at the end.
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


def _print_setup(setup: SessionSetup) -> None:
    print(f"Session {setup.session_id}")
    print(f"  Candidate:  {setup.candidate_name}")
    print(f"  Role:       {setup.target_role} ({setup.seniority}) at {setup.company}")
    print(f"  Questions:  {setup.role_id} set")
    if setup.role_note:
        print(f"  Note:       {setup.role_note}")
    print(f"  Round:      {setup.round_type.label}, {setup.length_minutes} minutes")
    if setup.has_resume:
        print(f"  Resume:     loaded from {setup.resume_source}, {len(setup.resume_text)} characters")
    else:
        print("  Resume:     none")
    if setup.resume_warning:
        print(f"  Warning:    {setup.resume_warning}")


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
        )
    except ValidationError as exc:
        print("Setup is not valid:")
        for err in exc.errors():
            field = ".".join(str(p) for p in err["loc"])
            msg = err["msg"].removeprefix("Value error, ")
            print(f"  {field}: {msg}" if field else f"  {msg}")
        return None


def _research(setup: SessionSetup, args: argparse.Namespace) -> CompanyBrief:
    print("Researching..." if args.refresh else "Researching (using the cache where possible)...")
    brief = build_brief(setup.company, setup.target_role, refresh=args.refresh, official_site=args.official_site)
    parts = {"Company facts": brief.company_part, "Role facts": brief.role_part}
    for label, part in parts.items():
        where = "cache" if part.from_cache else f"{part.searches} search(es)"
        by = f", written by {part.written_by}" if part.written_by else ""
        print(f"  {label}: {part.status} from {where}{by}")
    print(f"  Searches used this run: {brief.searches_used} of 5")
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


def _brief_for(setup: SessionSetup, args: argparse.Namespace) -> CompanyBrief | None:
    if setup.round_type in (RoundType.EXPERIENCE, RoundType.SCREENING):
        # These rounds are built from the resume and fixed openers. No company
        # facts go into them, so no searches are spent.
        print("Research skipped: this round does not use company facts.")
        return None
    brief = _research(setup, args)
    trusted = sum(1 for f in brief.facts if f.source_label != "unverified")
    print(f"  Brief facts: {trusted} usable in questions, {len(brief.facts) - trusted} background only")
    return brief


def cmd_plan(args: argparse.Namespace) -> int:
    setup = _setup_from(args)
    if setup is None:
        return 2
    _print_setup(setup)
    print()
    brief = _brief_for(setup, args)
    print()
    print("Planning the round...")
    try:
        plan = plan_round(setup, brief)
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


def read_answer(prompt: str, *, read_line=input, more_waiting=_lines_waiting, interactive=None) -> str:
    """One answer from the terminal.

    A pasted answer with several paragraphs arrives as several lines at
    once. After the first line, any lines already waiting are joined into
    the same answer, so a paste is never split into separate answers. A
    typed answer still ends with one Enter. Piped input (scripts, tests)
    stays one line per answer.
    """
    first = read_line(prompt)
    if interactive is None:
        interactive = sys.stdin.isatty()
    if not interactive:
        return first
    lines = [first]
    while more_waiting():
        lines.append(read_line(""))
    return "\n".join(lines).strip()


class _Conversation:
    """Prints the session as it happens and feeds answers back into the graph."""

    def __init__(self, graph, config: dict, show_triage: bool):
        self.graph, self.config, self.show_triage = graph, config, show_triage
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
            print("\n" + "-" * 60 + "\nType your answers. /quit saves and stops; continue later with --continue.")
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
        from app.interview.transcript import format_summary, save_transcript

        session_id = self.config["configurable"]["thread_id"]
        while True:
            self.show(self.graph.get_state(self.config).values)
            if payload is None:
                break
            if payload.get("type") == "confirm_company":
                print(f"\n{payload['prompt']}")
            try:
                answer = read_answer("\nYou: " if payload.get("type") != "confirm_company" else "> ")
            except (EOFError, KeyboardInterrupt):
                answer = "/quit"
            if answer.strip().lower() in ("/quit", "/exit"):
                print(f"\nSaved. Continue later with:  uv run python -m app.cli interview --continue {session_id}")
                return 0
            payload = pending_interrupt(self.graph.invoke(Command(resume=answer), self.config))
        values = self.graph.get_state(self.config).values
        path = save_transcript(values)
        print()
        print(format_summary(values, path))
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
    print("\nPlanning the round...")
    config = run_config(setup.session_id)
    convo = _Conversation(graph, config, args.show_triage)
    return convo.run(pending_interrupt(graph.invoke(initial_state(setup, brief), config)))


def _add_setup_args(p: argparse.ArgumentParser, required: bool = True) -> None:
    p.add_argument("--name", required=required, help="Candidate name")
    p.add_argument("--company", required=required)
    p.add_argument("--role", required=required, help="Target role, like 'Product Manager'")
    p.add_argument("--round", required=required,
                   help=", ".join(t.value for t in RoundType) + " (experience needs --resume)")
    p.add_argument("--seniority", required=required, help="Like 'PM' or 'Lead PM'")
    p.add_argument("--resume", default=None, help="Resume text, or a path to a .pdf, .txt or .md file")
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
    i.set_defaults(func=cmd_interview)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
