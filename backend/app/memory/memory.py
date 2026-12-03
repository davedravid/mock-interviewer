"""Memory across sessions: skill levels in Supabase and a short summary the planner reads.

The summary is built by code, not a model, and capped at MAX_SUMMARY_WORDS.
It stays short on purpose: a small planner model follows a few clear facts
better than a long history, and the planner prompt has to fit Groq's
budget of 8,000 tokens a minute.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from app.memory.skills import DIMENSIONS, RECENT_SESSIONS, TAGS, rebuild, weak_skills, weak_topics
from app.storage.supabase_store import Store

MAX_SUMMARY_WORDS = 300
AVOID_SESSIONS = 3  # bank questions from this many recent sessions are not asked again
MAX_STORIES_LISTED = 12
OPENER_PREFIX = "sc-"


# --- reading sessions back ------------------------------------------------------------------


def _transcript(turn_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for r in sorted(turn_rows, key=lambda r: r["turn_id"]):
        t = {"turn_id": r["turn_id"], "speaker": r["speaker"], "kind": r["kind"], "text": r["text"],
             "timestamp": r.get("spoken_at") or "", "question_id": r.get("question_id")}
        if r.get("triage_label"):
            t["triage"] = {"label": r["triage_label"], "missing": r.get("triage_missing") or [],
                           "reason": r.get("triage_reason") or "", "by": r.get("triage_by") or ""}
        out.append(t)
    return out


def recent_sessions(store: Store, user_id: str, n: int = RECENT_SESSIONS) -> list[dict[str, Any]]:
    """The last n real sessions, newest first, in the same shape as the interview state.

    Practice tests (is_test) are left out, so they never count in skill
    levels, stories used, the last session or the questions not repeated.
    """
    sessions = store.select("sessions", user_id, eq={"is_test": False}, order="started_at.desc.nullslast", limit=n,
                            columns="session_id,company,round_type,started_at,status,plan,summary")
    sessions = sorted(sessions, key=lambda s: s.get("started_at") or "", reverse=True)
    out = []
    for s in sessions:
        eq = {"session_id": s["session_id"]}
        records = store.select("question_records", user_id, eq=eq, order="position.asc")
        turns = store.select("turns", user_id, eq=eq)
        grades = store.select("grades", user_id, eq=eq)
        out.append({**s, "questions": records, "transcript": _transcript(turns), "grades": grades})
    return out


# --- skills ------------------------------------------------------------------------------


def refresh_skills(store: Store, user_id: str) -> dict[str, dict[str, Any]]:
    """Rebuild the skills rows from the grades of the last RECENT_SESSIONS real sessions. Safe to run again."""
    levels = rebuild(recent_sessions(store, user_id))
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    rows = [{"user_id": user_id, "skill": skill, "level": v["level"], "updated_at": now,
             "evidence": {"scores": v["scores"], "average": v["average"], "turns": v["evidence"]}}
            for skill, v in levels.items()]
    store.upsert("skills", rows)
    for old in store.select("skills", user_id, columns="skill"):
        if old["skill"] not in levels:
            store.delete("skills", user_id, {"skill": old["skill"]})
    return levels


def stored_levels(store: Store, user_id: str) -> dict[str, dict[str, Any]]:
    rows = {r["skill"]: r for r in store.select("skills", user_id)}
    return {d: {"level": rows[d]["level"], "scores": rows[d]["evidence"].get("scores", 0),
                "average": rows[d]["evidence"].get("average", float(rows[d]["level"])),
                "evidence": rows[d]["evidence"].get("turns", [])}
            for d in DIMENSIONS if d in rows}


# --- the planner's memory --------------------------------------------------------------------


def stories_used(sessions: list[dict[str, Any]], company: str | None = None) -> list[str]:
    """Titles of stories used in these sessions (optionally with one company), newest first, no repeats."""
    titles: list[str] = []
    for s in sessions:
        if company and (s.get("company") or "").strip().lower() != company.strip().lower():
            continue
        for u in (s.get("summary") or {}).get("stories_used") or []:
            if u.get("title") and u["title"] not in titles:
                titles.append(u["title"])
    return titles


def avoid_ids(sessions: list[dict[str, Any]]) -> list[str]:
    """Bank questions asked in the last AVOID_SESSIONS sessions. Screening openers and resume questions are exempt."""
    ids: list[str] = []
    for s in sessions[:AVOID_SESSIONS]:
        for q in (s.get("plan") or {}).get("questions", []):
            qid = q["bank_id"]
            if q.get("kind", "bank") == "bank" and not qid.startswith(OPENER_PREFIX) and qid not in ids:
                ids.append(qid)
    return ids


def _date(iso: str | None) -> str:
    if not iso:
        return "an unknown date"
    try:
        d = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    except ValueError:
        return iso[:10]
    return f"{d.day} {d.strftime('%b %Y')}"


def summary_text(weak: list[tuple[str, int]], stories: list[str], company: str,
                 last: dict[str, Any] | None) -> str:
    """The few facts the planner sees, at most MAX_SUMMARY_WORDS words."""
    lines = []
    if weak:
        lines.append("Weak skills: " + ", ".join(f"{DIMENSIONS[d]} (level {lv} of 5)" for d, lv in weak) + ".")
        topics = weak_topics([d for d, _ in weak])
        if topics:
            lines.append("Questions tagged " + ", ".join(TAGS[t] for t in topics) + " work on these.")
    else:
        lines.append("Weak skills: none known yet.")
    if stories:
        lines.append(f"Stories already used with {company}: " + "; ".join(stories[:MAX_STORIES_LISTED]) + ".")
    if last:
        round_type = (last.get("round_type") or "").replace("_", " ")
        lines.append(f"Last session: {_date(last.get('started_at'))}, a {round_type} round with {last.get('company')}.")
    words = " ".join(lines).split()
    if len(words) > MAX_SUMMARY_WORDS:
        return " ".join(words[:MAX_SUMMARY_WORDS - 1]) + " ..."
    return "\n".join(lines)


def build_memory(sessions: list[dict[str, Any]], levels: dict[str, dict[str, Any]], company: str) -> dict[str, Any]:
    """Everything the planner gets from the past, as plain JSON."""
    weak = [(d, levels[d]["level"]) for d in weak_skills(levels)]
    stories = stories_used(sessions, company)
    last = sessions[0] if sessions else None
    # The planner matches questions by topic tag, so weak dimensions go in as their topics.
    return {"weak_skills": weak_topics([d for d, _ in weak]), "weak_dimensions": [d for d, _ in weak],
            "avoid_ids": avoid_ids(sessions),
            "stories_used": stories, "text": summary_text(weak, stories, company, last)}


def load_memory(store: Store, user_id: str, company: str) -> dict[str, Any]:
    """Read it from Supabase. Raises StoreError when Supabase is down; the caller plans without it."""
    sessions = recent_sessions(store, user_id)
    return build_memory(sessions, stored_levels(store, user_id), company)


def load_session(store: Store, user_id: str, session_id: str) -> dict[str, Any] | None:
    """One session from Supabase in the interview state shape, with its grades. None if it is not there."""
    rows = store.select("sessions", user_id, eq={"session_id": session_id})
    if not rows:
        return None
    s = rows[0]
    eq = {"session_id": session_id}
    return {**s, "setup": s.get("setup") or {"candidate_name": s.get("candidate_name")},
            "questions": store.select("question_records", user_id, eq=eq, order="position.asc"),
            "transcript": _transcript(store.select("turns", user_id, eq=eq)),
            "grades": store.select("grades", user_id, eq=eq)}
