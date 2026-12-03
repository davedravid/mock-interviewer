"""Steps 2.3 and 3.1: skills from the grader's scores, the planner's memory and the memory rules. Fakes only."""

import json
import re
from pathlib import Path

import pytest

from app import cli
from app.memory.memory import (
    MAX_SUMMARY_WORDS, avoid_ids, build_memory, load_memory, recent_sessions, refresh_skills, stored_levels,
    summary_text,
)
from app.memory.skills import (
    DIMENSION_TOPICS, DIMENSIONS, MAX_EVIDENCE, RECENT_SESSIONS, SKILLS, TAGS, level, question_skills, rebuild,
    skills_for_point, weak_skills, weak_topics,
)
from app.planning.bank import load_bank
from app.planning.planner import fallback_plan, format_plan, plan_round
from app.storage.sessions import delete_my_data, remote_counts, upload
from app.storage.supabase_store import StoreError
from tests.test_planner import BRIEF, FakeChat, q, setup
from tests.test_storage import ME, OTHER
from tests.test_stories import Store as StoryStore

BANK = load_bank()
PM = BANK.role("product_manager")
ALL_POINTS = ([p for x in PM.questions + PM.screening_openers for p in x.strong_answer]
              + PM.resume_question.strong_answer)


class Store(StoryStore):
    """The story test store, plus ordering and limits the way PostgREST applies them."""

    def select(self, table, user_id, *, eq=None, order=None, limit=None, columns="*"):
        rows = super().select(table, user_id, eq=eq, columns=columns)
        if order:
            field, direction = order.split(".")[:2]
            rows.sort(key=lambda r: r.get(field) or "", reverse=direction == "desc")
        return rows[:limit] if limit else rows


# --- a session in the shape the interview state has -------------------------------------------------


def turn(n, qid, label=None, missing=(), kind="answer", speaker="candidate", day=1):
    t = {"turn_id": f"t{n:03d}", "speaker": speaker, "kind": kind, "text": "words", "question_id": qid,
         "timestamp": f"2026-12-{day:02d}T10:{n:02d}:00+00:00"}
    if label:
        t["triage"] = {"label": label, "missing": list(missing), "reason": "", "by": "fake"}
    return t


def session(sid, answers, day=1, company="Acme", round_type="metrics_analytics"):
    """answers: (bank id, status, label, missing) per question."""
    plan_qs, records, transcript = [], [], []
    for i, (qid, status, label, missing) in enumerate(answers, 1):
        bq = PM.get(qid)
        plan_qs.append({"bank_id": qid, "kind": "bank", "rubric": list(bq.strong_answer), "position": i,
                        "minutes": 5, "bank_text": bq.text, "text": bq.text, "follow_ups": list(bq.follow_ups)})
        records.append({"position": i, "question_id": qid, "status": status, "follow_ups": 0, "seconds": 60.0,
                        "last_label": label})
        transcript.append(turn(len(transcript) + 1, qid, kind="ask", speaker="interviewer", day=day))
        if label:
            transcript.append(turn(len(transcript) + 1, qid, label, missing, day=day))
    return {"session_id": sid, "status": "done", "company": company, "round_type": round_type,
            "started_at": f"2026-12-{day:02d}T10:00:00+00:00", "plan": {"round_type": round_type, "questions": plan_qs},
            "questions": records, "transcript": transcript, "summary": {}}


def metric_q():
    """A metrics question whose rubric maps to the metrics skill."""
    return next(x for x in PM.for_round(round_type="metrics_analytics") if "metrics" in question_skills(x.strong_answer))


# --- the skill rules -------------------------------------------------------------------------------


def test_keyword_rules_cover_almost_every_rubric_point():
    unmapped = [p for p in ALL_POINTS if not skills_for_point(p)]
    coverage = 1 - len(unmapped) / len(ALL_POINTS)
    print(f"\nRubric points: {len(ALL_POINTS)}, mapped {coverage:.1%}, unmapped {len(unmapped)} (ignored)")
    assert coverage >= 0.95
    for skill in SKILLS:  # every skill can actually be measured
        assert sum(1 for p in ALL_POINTS if skill in skills_for_point(p)) >= 30, skill


def test_points_map_to_the_skills_they_name():
    assert "metrics" in skills_for_point("Says how they would measure fewer late payments")
    assert "trade_offs" in skills_for_point("Weighs two or three options and picks one with a clear reason")
    assert "stakeholders" in skills_for_point("Involves legal, engineering and customer-facing teams early")
    assert "ownership" in skills_for_point("Makes their own role clear, separate from the team")
    assert skills_for_point("Gives an example") == []  # unmapped points are ignored


# --- levels from the grader's scores ---------------------------------------------------------------


def grade(qid, dim, score, turn="t002", verified=True, low=False):
    return {"question_id": qid, "dimension": dim, "score": score, "turn_id": turn, "verified": verified,
            "low_confidence": low, "reason": "r", "quote": "a checked quote here" if verified else None,
            "graded_by": "fake"}


def graded(s, *rows):
    s["grades"] = list(rows)
    return s


def test_level_is_the_average_rounded_half_up():
    assert [level([1]), level([2, 3]), level([3, 3, 4]), level([4, 5]), level([5])] == [1, 3, 3, 5, 5]


def test_only_checked_scores_count_in_levels():
    mq = metric_q()
    s = graded(session("s", [(mq.id, "answered", "complete", [])]),
               grade(mq.id, "impact", 5), grade(mq.id, "impact", 1, verified=False),
               grade(mq.id, "depth", 1, low=True))
    levels = rebuild([s])
    assert levels["impact"] == {"level": 5, "scores": 1, "average": 5.0, "evidence": [["s", "t002"]]}
    assert "depth" not in levels  # low confidence never counts


def test_rebuild_uses_only_the_last_ten_sessions_and_keeps_ten_turns_of_evidence():
    mq = metric_q()
    good = [graded(session(f"new{i}", [(mq.id, "answered", "complete", [])], day=20 - i), grade(mq.id, "impact", 5))
            for i in range(RECENT_SESSIONS)]
    old_bad = [graded(session(f"old{i}", [(mq.id, "answered", "complete", [])], day=1), grade(mq.id, "impact", 1))
               for i in range(5)]
    levels = rebuild(good + old_bad)  # newest first, like recent_sessions returns them
    assert levels["impact"]["level"] == 5  # the old bad sessions are past the window
    assert len(levels["impact"]["evidence"]) == MAX_EVIDENCE
    assert all(sid.startswith("new") for sid, _ in levels["impact"]["evidence"])


def test_a_dimension_needs_two_scores_to_be_weak():
    levels = {"impact": {"level": 1, "scores": 1, "average": 1.0}, "depth": {"level": 2, "scores": 4, "average": 2.0},
              "structure": {"level": 5, "scores": 9, "average": 5.0}}
    assert weak_skills(levels) == ["depth"]


def test_on_a_tie_the_lower_average_then_more_scores_is_weaker():
    levels = {"structure": {"level": 3, "scores": 2, "average": 3.0},
              "impact": {"level": 3, "scores": 7, "average": 3.0},
              "depth": {"level": 3, "scores": 2, "average": 2.5}}
    assert weak_skills(levels) == ["depth", "impact", "structure"]


def test_weak_dimensions_map_to_question_topics_for_the_planner():
    assert weak_topics(["impact", "structure", "ownership"]) == ["metrics", "impact", "ownership", "stakeholders"]
    assert set(DIMENSION_TOPICS) == set(DIMENSIONS)
    assert all(t in TAGS for ts in DIMENSION_TOPICS.values() for t in ts)
    sessions = [graded(session("s", [(metric_q().id, "answered", "complete", [])]))]
    levels = {"impact": {"level": 2, "scores": 3, "average": 2.0}, "communication": {"level": 1, "scores": 3,
                                                                                    "average": 1.0}}
    memory = build_memory(sessions, levels, "Acme")
    assert memory["weak_dimensions"] == ["communication", "impact"]
    assert memory["weak_skills"] == ["metrics", "impact"]  # communication has no topic
    assert "communication (level 1 of 5)" in memory["text"]


def stored(store, *sessions_):
    store.upsert("users", [{"user_id": ME, "display_name": "Test"}])
    for s in sessions_:
        store.upsert("sessions", [{"session_id": s["session_id"], "user_id": ME, "company": s["company"],
                                   "round_type": s["round_type"], "started_at": s["started_at"],
                                   "status": s["status"], "plan": s["plan"], "summary": s["summary"],
                                   "is_test": s.get("is_test", False)}])
        store.upsert("question_records", [{**r, "session_id": s["session_id"], "user_id": ME}
                                          for r in s["questions"]])
        store.upsert("turns", [{"session_id": s["session_id"], "turn_id": t["turn_id"], "user_id": ME,
                                "speaker": t["speaker"], "kind": t["kind"], "text": t["text"],
                                "spoken_at": t["timestamp"], "question_id": t["question_id"],
                                "triage_label": (t.get("triage") or {}).get("label"),
                                "triage_missing": (t.get("triage") or {}).get("missing")}
                               for t in s["transcript"]])
        store.upsert("grades", [{**g, "session_id": s["session_id"], "user_id": ME} for g in s.get("grades", [])])
    return store


def test_refresh_is_idempotent_so_a_regrade_or_sync_never_double_counts():
    mq = metric_q()
    s = graded(session("s1", [(mq.id, "answered", "off_topic", [])]), grade(mq.id, "impact", 2),
               grade(mq.id, "depth", 4))
    store = stored(Store(), s)
    first = refresh_skills(store, ME)
    stored(store, s)  # the same session saved again, as a resave or a sync does
    second = refresh_skills(store, ME)
    assert first == second
    assert stored_levels(store, ME)["impact"] == first["impact"]
    assert len(store.select("skills", ME)) == len(first) == 2


def test_old_keyword_skill_rows_are_removed_at_the_next_refresh():
    mq = metric_q()
    store = stored(Store(), graded(session("s1", [(mq.id, "answered", "complete", [])]), grade(mq.id, "impact", 4)))
    store.upsert("skills", [{"user_id": ME, "skill": "metrics", "level": 2, "evidence": {"points": 3, "shown": 1}}])
    refresh_skills(store, ME)
    assert [r["skill"] for r in store.select("skills", ME)] == ["impact"]


def test_recent_sessions_read_back_the_grades():
    mq = metric_q()
    s = graded(session("s1", [(mq.id, "answered", "complete", [])]), grade(mq.id, "impact", 3))
    [back] = recent_sessions(stored(Store(), s), ME)
    assert [(g["dimension"], g["score"]) for g in back["grades"]] == [("impact", 3)]
    assert rebuild([back]) == rebuild([s])


def test_an_ungraded_session_gives_no_levels():
    from tests.test_storage import played

    store = Store()
    upload(store, ME, played())
    assert refresh_skills(store, ME) == {}


# --- the planner's memory --------------------------------------------------------------------------


def test_summary_stays_under_300_words_even_with_a_long_history():
    weak = [(d, 1) for d in list(DIMENSIONS)[:3]]
    stories = [f"A very long story title number {i} about launching many things" for i in range(200)]
    text = summary_text(weak, stories, "Acme", {"started_at": "2026-12-03T10:00:00+00:00",
                                                "round_type": "metrics_analytics", "company": "Acme"})
    assert len(text.split()) <= MAX_SUMMARY_WORDS
    short = summary_text([("impact", 2)], ["Streamly Rooms launch"], "Acme",
                         {"started_at": "2026-12-03T10:00:00+00:00", "round_type": "metrics_analytics",
                          "company": "Acme"})
    assert short == ("Weak skills: numbers and impact (level 2 of 5).\n"
                     "Questions tagged metrics, impact work on these.\n"
                     "Stories already used with Acme: Streamly Rooms launch.\n"
                     "Last session: 3 Dec 2026, a metrics analytics round with Acme.")


def test_memory_lists_stories_used_with_this_company_only_and_questions_to_avoid():
    a = session("a", [("ma-01", "answered", "complete", [])], day=5, company="Acme")
    a["summary"] = {"stories_used": [{"title": "Streamly Rooms launch"}]}
    b = session("b", [("ma-02", "answered", "complete", []), ("sc-01", "answered", "complete", [])], day=4,
                company="Other Co")
    b["summary"] = {"stories_used": [{"title": "Pricing strategy revision"}]}
    old = session("old", [("ma-03", "answered", "complete", [])], day=1)
    c = session("c", [("ma-04", "answered", "complete", [])], day=3)
    memory = build_memory([a, b, c, old], {}, "acme")
    assert memory["stories_used"] == ["Streamly Rooms launch"]
    assert memory["avoid_ids"] == ["ma-01", "ma-02", "ma-04"]  # last 3 sessions, openers exempt


# --- planner rules ------------------------------------------------------------------------------------


def weak_memory(*skills, avoid=()):
    return {"weak_skills": list(skills), "avoid_ids": list(avoid), "text": "Weak skills: test."}


def ps_by(skill, hit=True):
    return [x.id for x in PM.for_round(round_type="product_sense")
            if (skill in question_skills(x.strong_answer)) == hit]


def test_questions_from_the_last_three_sessions_are_not_offered_again():
    from tests.test_planner import GOOD

    avoid = [x["bank_id"] for x in GOOD["questions"][:2]]
    reply = {"questions": [q(i) for i in ps_by("nothing", hit=False) if i not in avoid][:6]}
    chat = FakeChat(GOOD, reply)
    plan = plan_round(setup(), BRIEF, chat_factory=lambda: chat, bank=BANK, memory=weak_memory(avoid=avoid))
    first_prompt = chat.calls[0][1].content
    assert all(f"\n{i} [" not in first_prompt for i in avoid)
    assert "not in the bank list" in chat.calls[1][-1].content  # GOOD used them, so it was retried
    assert not {x.bank_id for x in plan.questions} & set(avoid)


def test_two_picks_must_work_on_a_weak_skill_with_one_retry():
    hits, misses = ps_by("metrics"), ps_by("metrics", hit=False)
    bad = {"questions": [q(i) for i in misses[:6]]}
    good = {"questions": [q(i) for i in hits[:2] + misses[:4]]}
    chat = FakeChat(bad, good)
    plan = plan_round(setup(), BRIEF, chat_factory=lambda: chat, bank=BANK, memory=weak_memory("metrics"))
    system, user = chat.calls[0][0].content, chat.calls[0][1].content
    assert "weak at: metrics" in system and "At least 2" in system
    assert "From past sessions:\nWeak skills: test." in user
    assert re.search(r"\nps-\d\d \[[^\]]*metrics", user)  # the tags are shown
    assert "only 0 picks carry a weak skill tag (metrics); at least 2 must" in chat.calls[1][-1].content
    assert [x.bank_id for x in plan.questions if x.targets] == hits[:2]
    assert ">> Works on your weak skill: metrics" in format_plan(plan)


def test_after_a_second_miss_the_fallback_puts_two_weak_skill_questions_first():
    misses = ps_by("metrics", hit=False)
    bad = {"questions": [q(i) for i in misses[:6]]}
    chat = FakeChat(bad, bad)
    plan = plan_round(setup(), BRIEF, chat_factory=lambda: chat, bank=BANK, memory=weak_memory("metrics"))
    assert plan.fallback and len(chat.calls) == 2
    assert [bool(x.targets) for x in plan.questions[:2]] == [True, True]


def test_fallback_alone_also_skips_recent_questions():
    pool = [x.id for x in PM.for_round(round_type="product_sense")]
    plan = fallback_plan(setup(), BANK, "test", memory=weak_memory("metrics", avoid=pool[:20]))
    assert not {x.bank_id for x in plan.questions} & set(pool[:20])


@pytest.mark.parametrize("round_type", ["screening", "experience"])
def test_experience_and_screening_rounds_skip_the_weak_skill_rule(round_type):
    from app.session.setup import SessionSetup
    from tests.test_storage import RESUME

    s = SessionSetup(candidate_name="Test", target_role="Product Manager", company="Acme", round_type=round_type,
                     seniority="PM", length_minutes=30, session_id="session-1", resume_text=RESUME)
    reply = {"questions": [{"resume_line": "R1", "question": "Walk me through Streamly Rooms?", "minutes": 5}]}
    with_memory = plan_round(s, None, chat_factory=lambda: FakeChat(reply), bank=BANK,
                             memory=weak_memory("metrics"))
    without = plan_round(s, None, chat_factory=lambda: FakeChat(reply), bank=BANK)
    assert with_memory.model_dump() == without.model_dump()
    assert cli._load_memory(s) is None  # not even read


def test_planning_with_no_memory_has_no_weak_rule():
    from tests.test_planner import GOOD

    chat = FakeChat(GOOD)
    plan = plan_round(setup(), BRIEF, chat_factory=lambda: chat, bank=BANK, memory=None)
    assert "weak at" not in chat.calls[0][0].content and "From past sessions" not in chat.calls[0][1].content
    assert not any(x.targets for x in plan.questions)


def test_planning_goes_on_without_memory_when_supabase_is_offline(monkeypatch, capsys):
    store = Store()
    store.down = True
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    assert cli._load_memory(setup()) is None
    out = capsys.readouterr().out
    assert out.count("\n") == 1 and "planned without your past sessions" in out
    with pytest.raises(StoreError):
        load_memory(store, ME, "Acme")


# --- the memory command and delete-my-data ------------------------------------------------------------


def test_memory_command_shows_levels_stories_sessions_and_the_planner_summary(monkeypatch, capsys):
    mq = metric_q()
    s = session("s1", [(mq.id, "answered", "off_topic", []), ("ma-02", "answered", "dont_know", [])], day=3)
    graded(s, grade(mq.id, "impact", 1), grade("ma-02", "impact", 1, turn="t004"))
    s["summary"] = {"answered": 2, "questions": 2, "stories_used": [{"title": "Streamly Rooms launch"}]}
    store = stored(Store(), s)
    refresh_skills(store, ME)
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    assert cli.main(["memory"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"numbers and impact\s+level 1  \(average 1.0 from 2 checked score", out)
    assert "Acme: Streamly Rooms launch" in out
    assert "What the planner would read for Acme" in out and "Weak skills: " in out
    assert f"Not asked again (from your last 3 sessions): {mq.id}, ma-02" in out


def test_delete_my_data_removes_skills_and_stories_too(tmp_path):
    mq = metric_q()
    store = stored(Store(), graded(session("s1", [(mq.id, "answered", "off_topic", [])]), grade(mq.id, "impact", 2)))
    refresh_skills(store, ME)
    store.upsert("stories", [{"story_id": "x", "user_id": ME, "title": "t", "status": "draft"}])
    store.upsert("users", [{"user_id": OTHER}])
    store.upsert("skills", [{"user_id": OTHER, "skill": "metrics", "level": 3, "evidence": {}}])
    assert remote_counts(store, ME)["skills"] > 0
    delete_my_data(store, ME, tmp_path, tmp_path / "sessions.sqlite")
    assert all(n == 0 for n in remote_counts(store, ME).values())
    assert remote_counts(store, OTHER)["skills"] == 1  # nobody else's rows


def test_in_the_database_skills_and_stories_cascade_from_users():
    sql = " ".join(p.read_text(encoding="utf-8").lower()
                   for p in (Path(__file__).resolve().parents[2] / "supabase" / "migrations").glob("*.sql"))
    for table in ("skills", "stories", "grades", "contests"):
        body = re.search(rf"create table (?:if not exists )?public\.{table} \((.*?)\n\);", sql, re.DOTALL).group(1)
        assert "references public.users (user_id) on delete cascade" in body, table


def test_tags_name_every_skill():
    assert set(TAGS) == set(SKILLS)


# --- practice tests never count --------------------------------------------------------------------------------


def test_a_practice_test_is_saved_but_left_out_of_skills_and_memory():
    mq = metric_q()
    real = graded(session("real", [(mq.id, "answered", "complete", [])], day=2), grade(mq.id, "impact", 5))
    test = graded(session("test", [(mq.id, "skipped", "skip_request", []), ("ma-02", "answered", "complete", [])],
                          day=3), grade("ma-02", "impact", 1), grade("ma-02", "depth", 1))
    test["is_test"] = True
    test["summary"] = {"stories_used": [{"title": "Streamly Rooms launch"}]}
    store = stored(Store(), real, test)
    levels = refresh_skills(store, ME)
    assert levels == {"impact": {"level": 5, "scores": 1, "average": 5.0, "evidence": [["real", "t002"]]}}
    memory = load_memory(store, ME, "Acme")
    assert memory["avoid_ids"] == [mq.id] and memory["stories_used"] == []
    assert len(store.select("sessions", ME)) == 2  # still saved


def test_the_practice_test_flag_reaches_the_session_row():
    from app.storage.rows import session_row
    from tests.test_storage import played

    values = played()
    assert session_row(ME, values, None)["is_test"] is False
    values["setup"] = {**values["setup"], "practice_test": True}
    assert session_row(ME, values, None)["is_test"] is True


def test_interview_has_a_practice_test_flag():
    import argparse

    args = argparse.Namespace(name="Test", resume=None, role="Product Manager", company="Acme",
                              round="metrics_analytics", seniority="PM", minutes=15, practice_test=True)
    assert cli._setup_from(args).practice_test is True


def test_mark_test_flags_the_session_and_shows_levels_before_and_after(monkeypatch, capsys, tmp_path):
    mq = metric_q()
    real = graded(session("real", [(mq.id, "answered", "complete", [])], day=2), grade(mq.id, "impact", 5))
    oops = graded(session("oops", [(mq.id, "answered", "complete", [])], day=3), grade(mq.id, "impact", 1))
    store = stored(Store(), real, oops)
    refresh_skills(store, ME)
    local = tmp_path / "oops.json"
    local.write_text(json.dumps({"session_id": "oops", "synced": True, "setup": {"company": "Acme"}}), encoding="utf-8")
    monkeypatch.setattr("app.interview.transcript.TRANSCRIPT_DIR", tmp_path)
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    assert cli.main(["mark-test", "oops"]) == 0
    out = capsys.readouterr().out
    before, after = out.split("Skill levels after:")
    assert re.search(r"numbers and impact\s+level 3 ", before)
    assert re.search(r"numbers and impact\s+level 5 ", after)
    assert store.select("sessions", ME, eq={"session_id": "oops"})[0]["is_test"] is True
    assert json.loads(local.read_text(encoding="utf-8"))["setup"]["practice_test"] is True
    assert cli.main(["mark-test", "nope"]) == 2


def test_sync_keeps_the_practice_test_flag_from_the_local_copy(tmp_path):
    from app.storage.sessions import sync_unsynced
    from tests.test_storage import played

    values = played()
    doc = {**values, "synced": False, "setup": {**values["setup"], "practice_test": True}}
    (tmp_path / f"{values['session_id']}.json").write_text(json.dumps(doc), encoding="utf-8")
    store = Store()
    sync_unsynced(store, ME, tmp_path, load_values=lambda sid: values)  # the session database lacks the flag
    assert store.select("sessions", ME)[0]["is_test"] is True


def test_mark_test_undo_counts_the_session_again(monkeypatch, capsys, tmp_path):
    mq = metric_q()
    oops = graded(session("oops", [(mq.id, "answered", "complete", [])], day=3), grade(mq.id, "impact", 1))
    oops["is_test"] = True
    store = stored(Store(), oops)
    monkeypatch.setattr("app.interview.transcript.TRANSCRIPT_DIR", tmp_path)
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    assert cli.main(["mark-test", "oops", "--undo"]) == 0
    assert "as a real session again" in capsys.readouterr().out
    assert store.select("sessions", ME)[0]["is_test"] is False
    assert stored_levels(store, ME)["impact"]["level"] == 1
