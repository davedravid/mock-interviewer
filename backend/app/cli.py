"""Command line entry point.

Step 1.1 has one command:
    uv run python -m app.cli research --name "Priya" --company "Razorpay" \
        --role "Product Manager" --round product_sense --seniority PM --resume C:\\path\\cv.pdf
"""

from __future__ import annotations

import argparse
import logging
import sys

from pydantic import ValidationError

from app.research.brief import build_brief, format_brief
from app.session.setup import RoundType, SessionSetup
from app.settings import load_settings


def _print_setup(setup: SessionSetup) -> None:
    print(f"Session {setup.session_id}")
    print(f"  Candidate:  {setup.candidate_name}")
    print(f"  Role:       {setup.target_role} ({setup.seniority}) at {setup.company}")
    print(f"  Round:      {setup.round_type.label}, {setup.length_minutes} minutes")
    if setup.has_resume:
        print(f"  Resume:     loaded from {setup.resume_source}, {len(setup.resume_text)} characters")
    else:
        print("  Resume:     none")
    if setup.resume_warning:
        print(f"  Warning:    {setup.resume_warning}")


def cmd_research(args: argparse.Namespace) -> int:
    try:
        setup = SessionSetup.from_inputs(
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
            print(f"  {field}: {err['msg']}")
        return 2

    _print_setup(setup)
    print()
    print("Researching..." if args.refresh else "Researching (using the cache where possible)...")
    brief = build_brief(setup.company, setup.target_role, refresh=args.refresh, official_site=args.official_site)

    parts = {"Company facts": brief.company_part, "Role facts": brief.role_part}
    for label, part in parts.items():
        where = "cache" if part.from_cache else f"{part.searches} search(es)"
        by = f", written by {part.written_by}" if part.written_by else ""
        print(f"  {label}: {part.status} from {where}{by}")
    print(f"  Searches used this run: {brief.searches_used} of 5")
    print()
    print(format_brief(brief))
    return 0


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
    r.add_argument("--name", required=True, help="Candidate name")
    r.add_argument("--company", required=True)
    r.add_argument("--role", required=True, help="Target role, like 'Product Manager'")
    r.add_argument("--round", required=True, help=", ".join(t.value for t in RoundType))
    r.add_argument("--seniority", required=True, help="Like 'PM' or 'Lead PM'")
    r.add_argument("--resume", default=None, help="Resume text, or a path to a .pdf, .txt or .md file")
    r.add_argument("--minutes", type=int, default=30, help="Interview length (default 30)")
    r.add_argument("--refresh", action="store_true", help="Ignore the cache and search again")
    r.add_argument("--official-site", default=None, metavar="DOMAIN",
                   help="The company's own website, like razorpay.com. Overrides auto-detection.")
    r.set_defaults(func=cmd_research)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
