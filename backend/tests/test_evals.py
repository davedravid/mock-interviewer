"""Step 3.3: the eval suite. Fake models only, costs nothing and sends no traces."""

import csv
import json
import os

import pytest
from langchain_core.messages import AIMessage

from app import cli
from app.evals import runner
from app.interview import interviewer as say
from app.interview import triage as triage_mod
from app.interview.state import MODEL_LABELS
from app.interview.triage import TOO_LONG_WORDS, code_triage
from app.planning.bank import default_bank
from tests.test_grading import Q3, scores, seeded, values
from tests.test_interview_graph import KNOWN_GAP_TWO_ASKS, TWO_ASK_LINES
from tests.test_planner import FakeChat
from tests.test_storage import ME

TRIAGE = runner.load_cases("triage")["cases"]
FOLLOW = runner.load_cases("follow_up")
PM = default_bank().role("product_manager")


class ScriptChat:
    """A fake model whose reply depends on what it was sent."""

    def __init__(self, fn):
        self.fn, self.calls, self.last_used = fn, [], None

    def invoke(self, messages):
        self.calls.append(messages)
        reply = self.fn(messages[1].content)
        return AIMessage(reply if isinstance(reply, str) else json.dumps(reply))


def case_for(text):
    return next(c for c in TRIAGE if c["answer"][:60] in text)


def perfect_triage(text):
    return {"label": case_for(text)["expected"], "reason": "fake", "missing": []}


def judge_says(targets_gap=True, one_ask=True, neutral=True):
    return lambda: ScriptChat(lambda _: {"targets_gap": targets_gap, "one_ask": one_ask, "neutral": neutral,
                                         "acknowledges": True, "reason": "fake"})


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RUNS_DIR", tmp_path / "runs")
    monkeypatch.setattr(runner, "SPOT_DIR", tmp_path / "spot")
    return tmp_path


# --- the cases themselves ------------------------------------------------------------------------


def test_the_triage_cases_cover_every_label_with_real_bank_questions():
    assert len(TRIAGE) == 46
    assert len({c["id"] for c in TRIAGE}) == 46
    labels = {c["expected"] for c in TRIAGE}
    assert set(MODEL_LABELS) - {"empty"} <= labels
    assert {"empty", "repeat_request", "too_long"} <= labels
    for c in TRIAGE:
        assert PM.get(c["bank_id"]), c["id"]
        assert set(c.get("accept", [])) <= set(MODEL_LABELS), c["id"]
    assert sum(1 for c in TRIAGE if c.get("tricky")) >= 5


def test_code_cases_are_decided_by_code_and_the_rest_reach_the_model():
    for c in TRIAGE:
        decided = code_triage(runner.case_answer(c))
        if c["expected"] in ("empty", "repeat_request", "too_long"):
            assert decided and decided.label == c["expected"], c["id"]
        elif c["expected"] == "check_in":
            # plain mic checks are caught in code; other wordings go to the model
            assert decided is None or decided.label == "check_in", c["id"]
        else:
            assert decided is None, c["id"]
    for c in TRIAGE:
        if c["expected"] == "too_long":
            assert len(runner.case_answer(c).split()) > TOO_LONG_WORDS


def test_twenty_follow_up_cases_use_exact_rubric_points_and_four_pushbacks_have_none():
    cases = FOLLOW["cases"]
    assert len(cases) == 24
    for c in cases:
        rubric = PM.get(c["bank_id"]).strong_answer
        if c.get("challenge"):  # a complete answer: nothing missing, the pushback finds the weak point
            assert c["missing"] == [], c["id"]
        else:
            assert c["missing"] and set(c["missing"]) <= set(rubric), c["id"]
        assert c["gap"].strip()
    assert sum(1 for c in cases if c.get("challenge")) == 4


def test_pushback_cases_send_the_challenge_focus():
    interviewer = FakeChat("Thanks, so you would add a reorder card. What would it cost you?")
    judge = ScriptChat(lambda _: {"targets_gap": True, "one_ask": True, "neutral": True})
    runner.run_follow_up(lambda: interviewer, lambda: judge)
    sent = [m[1].content for m in interviewer.calls]
    assert sum(say.CHALLENGE_FOCUS in x for x in sent) == 3 and sum(say.STORY_CHALLENGE_FOCUS in x for x in sent) == 1


def test_the_all_we_behavioural_case_is_in_and_its_follow_up_aims_at_the_own_role():
    fu01 = next(c for c in FOLLOW["cases"] if c["id"] == "fu-01")
    assert fu01["bank_id"] == "bh-02" and "5e55a0d1" in fu01["source"]
    assert say.story_focus(fu01["missing"], fu01["answer"]) == say.ROLE_FOCUS


def test_judge_checks_hold_every_known_two_ask_line_from_the_tests():
    lines = {line["text"]: line for line in FOLLOW["judge_checks"]["lines"]}
    for text in TWO_ASK_LINES + KNOWN_GAP_TWO_ASKS:
        assert text in lines and lines[text]["one_ask"] is False
    assert [line["text"] for line in lines.values() if line.get("known_gap")] == KNOWN_GAP_TWO_ASKS
    assert any(line["one_ask"] for line in lines.values())


# --- triage -----------------------------------------------------------------------------------------


def test_a_perfect_triage_model_scores_100():
    chat = ScriptChat(perfect_triage)
    part = runner.run_triage(lambda: chat)
    assert part["score"] == 100.0 and part["right"] == 46
    assert len(chat.calls) == 37  # the 9 code cases (5, plus 4 plain mic checks) never reach the model
    assert part["per_label"]["check_in"] == {"right": 6, "total": 6, "score": 100.0}
    assert part["per_label"]["vague_or_shallow"] == {"right": 8, "total": 8, "score": 100.0}


def test_triage_misses_are_counted_per_label_and_accept_lists_count_as_right():
    def reply(text):
        c = case_for(text)
        if c["id"] == "tr-09":
            return {"label": "complete"}  # the polished answer fools it
        if c["id"] == "tr-17":
            return {"label": "vague_or_shallow"}  # allowed by accept
        return {"label": c["expected"]}

    part = runner.run_triage(lambda: ScriptChat(reply))
    assert part["right"] == 45 and part["score"] == 97.8
    assert part["per_label"]["vague_or_shallow"]["right"] == 7
    [miss] = [i for i in part["items"] if not i["right"]]
    assert (miss["id"], miss["expected"], miss["got"]) == ("tr-09", "vague_or_shallow", "complete")


# --- follow-ups and the judge ---------------------------------------------------------------------------


def test_follow_ups_pass_only_when_they_hit_the_gap_with_one_ask():
    interviewer = FakeChat("What did you personally decide?")
    ok = {"targets_gap": True, "one_ask": True, "neutral": True}
    verdicts = iter([ok] * 22 + [{**ok, "targets_gap": False}, {**ok, "one_ask": False}])
    judge = ScriptChat(lambda _: next(verdicts))
    part = runner.run_follow_up(lambda: interviewer, lambda: judge)
    assert part["judged"] == 24 and part["score"] == round(100 * 22 / 24, 1)
    assert part["targets_gap"] == round(100 * 23 / 24, 1) and part["one_ask"] == round(100 * 23 / 24, 1)
    assert part["code_one_ask"] == 100.0
    assert part["fallback"] == 0
    # the judge sees the question, the answer, the gap and the line
    sent = judge.calls[0][1].content
    first = FOLLOW["cases"][0]
    assert first["gap"] in sent and first["answer"][:40] in sent and "What did you personally decide?" in sent


def test_a_judge_that_cannot_answer_is_left_out_not_counted_as_a_fail():
    replies = iter(["not json", "still not json"]
                   + [json.dumps({"targets_gap": True, "one_ask": True, "neutral": True})] * 40)
    judge = ScriptChat(lambda _: next(replies))
    part = runner.run_follow_up(lambda: FakeChat("What did you personally decide?"), lambda: judge)
    assert part["judge_failed"] == 1 and part["judged"] == 23 and part["score"] == 100.0
    assert part["items"][0]["passed"] is None and "judge_failed" in part["items"][0]


def test_judge_check_reports_whether_the_known_gap_is_caught():
    part = runner.run_judge_check(judge_says(one_ask=False))
    assert part["judged"] == 14 and part["known_gap_caught"] is True
    assert part["score"] == round(100 * 5 / 14, 1)  # only the five two-ask lines
    part = runner.run_judge_check(judge_says(one_ask=True))
    # the three plain one-ask lines and the two neutral acknowledgements; the four judging lines are missed
    assert part["known_gap_caught"] is False and part["score"] == round(100 * 5 / 14, 1)
    missed = {i["id"] for i in part["items"] if not i["right"]}
    assert {"jc-11", "jc-12", "jc-13", "jc-14"} <= missed


def test_tone_counts_the_lines_the_judge_calls_judging():
    interviewer = FakeChat("Thanks, so you started with the data. What did you personally decide?")
    ok = {"targets_gap": True, "one_ask": True, "neutral": True, "acknowledges": True}
    verdicts = iter([ok] * 22 + [{**ok, "neutral": False}, {**ok, "acknowledges": False}])
    judge = ScriptChat(lambda _: next(verdicts))
    follow = runner.run_follow_up(lambda: interviewer, lambda: judge)
    tone = runner.tone_from(follow)
    pct = round(100 * 23 / 24, 1)
    assert tone["judged"] == 24 and tone["score"] == pct and tone["acknowledges"] == pct
    assert [i["id"] for i in tone["items"] if not i["neutral"]] == [FOLLOW["cases"][22]["id"]]
    assert f"Warm but neutral follow-ups: {pct}%" in runner.summary_text({"run_id": "x", "prompt_versions": {},
                                                                       "parts": {"tone": tone}})


def test_a_praising_follow_up_is_never_used_even_when_the_model_insists():
    from app.interview.interviewer import FALLBACK_FOLLOW_UP

    interviewer = FakeChat("Great point. What did you personally decide?")
    judge = judge_says()
    follow = runner.run_follow_up(lambda: interviewer, judge)
    assert all(i["follow_up"] == FALLBACK_FOLLOW_UP and i["code_neutral"] for i in follow["items"])


# --- contested scores ---------------------------------------------------------------------------------


def contest(store, dimension, score, my_score, cid):
    store.upsert("contests", [{"contest_id": cid, "user_id": ME, "session_id": values()["session_id"],
                               "question_id": "bh-01", "dimension": dimension, "score": score, "quote": None,
                               "turn_id": None, "reason": "fake", "my_score": my_score, "for_eval": True}])


def test_contested_scores_are_graded_again_and_compared_with_your_score():
    store = seeded(values())
    contest(store, "impact", 4, 2, "c1")       # grader says 4 again: 2 away from yours
    contest(store, "ownership", 4, 5, "c2")    # grader says 4: within 1 of yours
    contest(store, "depth", 2, None, "c3")     # no score of yours: reported, not counted
    part = runner.run_contests(store, ME, lambda: FakeChat(scores()))
    assert part["total"] == 3 and part["scored"] == 2 and part["score"] == 50.0
    by = {i["contest_id"]: i for i in part["items"]}
    assert by["c1"]["new_score"] == 4 and by["c1"]["within_1"] is False
    assert by["c2"]["within_1"] is True and "within_1" not in by["c3"]


def test_no_contests_means_no_score_and_no_grader_call():
    store = seeded(values())
    part = runner.run_contests(store, ME, lambda: pytest.fail("the grader must not start"))
    assert part == {"score": None, "scored": 0, "total": 0, "items": []}


# --- runs, versions and comparing ----------------------------------------------------------------------


def run_with(run_id, **part_scores):
    run = {"run_id": run_id, "prompt_versions": runner.prompt_versions(), "parts": {}}
    for part, score in part_scores.items():
        run["parts"][part] = {"score": score, "items": []}
    return run


def test_a_prompt_change_changes_its_fingerprint_only(monkeypatch):
    before = runner.prompt_versions()
    monkeypatch.setattr(triage_mod, "SYSTEM_PROMPT", triage_mod.SYSTEM_PROMPT + " Be strict.")
    after = runner.prompt_versions()
    assert before["triage"] != after["triage"]
    assert {k: v for k, v in before.items() if k != "triage"} == {k: v for k, v in after.items() if k != "triage"}


def test_a_drop_of_more_than_5_points_blocks_and_exactly_5_does_not():
    text, blocked = runner.compare(run_with("a", triage=90.0, follow_up=80.0), run_with("b", triage=85.0, follow_up=74.5))
    assert blocked and "BLOCKED: Follow-ups" in text and "Triage labels" in text
    assert "-5.5" in text and "-5.0" in text
    _, blocked = runner.compare(run_with("a", triage=90.0), run_with("b", triage=85.0))
    assert not blocked


def test_compare_names_changed_prompts_and_cases_that_flipped(monkeypatch):
    a = run_with("a", triage=50.0)
    a["parts"]["triage"]["items"] = [{"id": "tr-01", "right": True, "got": "complete"},
                                     {"id": "tr-09", "right": False, "got": "complete"}]
    monkeypatch.setattr(say, "FOLLOW_UP_TASK", say.FOLLOW_UP_TASK + " Be brief.")
    b = run_with("b", triage=50.0)
    b["parts"]["triage"]["items"] = [{"id": "tr-01", "right": False, "got": "vague_or_shallow"},
                                     {"id": "tr-09", "right": True, "got": "vague_or_shallow"}]
    text, _ = runner.compare(a, b)
    assert "Prompts changed: follow_up" in text
    assert "tr-01: now wrong (now vague_or_shallow)" in text and "tr-09: now right" in text


def test_runs_are_saved_and_listed_in_order(dirs):
    runner.save_run(run_with("20261209-100000", triage=80.0))
    runner.save_run(run_with("20261209-110000", triage=85.0))
    assert runner.list_runs() == ["20261209-100000", "20261209-110000"]
    assert runner.load_run("20261209-110000")["parts"]["triage"]["score"] == 85.0


# --- tracing stays off ------------------------------------------------------------------------------------


def test_evals_never_trace_even_when_env_turns_tracing_on(monkeypatch):
    import langsmith.utils

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    langsmith.utils.get_env_var.cache_clear()
    with runner.no_tracing():
        assert langsmith.utils.tracing_is_enabled() is False
        assert os.environ["LANGSMITH_TRACING"] == "false"
    assert os.environ["LANGSMITH_TRACING"] == "true"  # put back afterwards
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    langsmith.utils.get_env_var.cache_clear()


# --- hand spot check ----------------------------------------------------------------------------------------


def judged_run(run_id="20261209-120000"):
    interviewer = FakeChat("What did you personally decide?")
    run = run_with(run_id)
    run["parts"]["follow_up"] = runner.run_follow_up(lambda: interviewer, judge_says(True, True))
    return run


def mark(path, gap="yes", one="yes"):
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    for r in rows:
        r["your_targets_gap"], r["your_one_ask"] = gap, one
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=runner.SPOT_COLUMNS)
        w.writeheader()
        w.writerows(rows)


def test_spot_check_sheet_has_5_follow_ups_and_no_judge_verdicts(dirs):
    run = judged_run()
    path = runner.write_spotcheck(run)
    assert path.name == "spotcheck_20261209-120000.csv"
    rows = list(csv.DictReader(path.open(encoding="utf-8-sig")))
    assert len(rows) == 5 and list(rows[0]) == runner.SPOT_COLUMNS
    assert all(r["your_targets_gap"] == "" and r["follow_up"] == "What did you personally decide?" for r in rows)
    assert runner.write_spotcheck(run) == path  # same run, same 5 picks
    assert [r["case_id"] for r in csv.DictReader(path.open(encoding="utf-8-sig"))] == [r["case_id"] for r in rows]


def test_spot_check_marks_are_read_back_as_agreement(dirs):
    run = judged_run()
    path = runner.write_spotcheck(run)
    mark(path, gap="yes", one="no")
    result = runner.read_spotcheck(path, run)
    assert result["marks"] == 10 and result["agreed"] == 5 and result["agreement"] == 50.0


def test_a_spot_check_with_blank_marks_is_refused(dirs):
    run = judged_run()
    path = runner.write_spotcheck(run)
    with pytest.raises(ValueError, match="yes or no"):
        runner.read_spotcheck(path, run)


# --- the CLI ------------------------------------------------------------------------------------------------


@pytest.fixture
def fake_cli(dirs, monkeypatch):
    store = seeded(values())
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    monkeypatch.setattr(cli, "_eval_chats", lambda: {
        "triage": lambda: ScriptChat(perfect_triage),
        "interviewer": lambda: FakeChat("What did you personally decide?"),
        "judge": judge_says(True, True),
        "grader": lambda: FakeChat(scores(), Q3)})
    return store


def test_evals_run_saves_a_run_writes_a_spot_check_and_compares_with_the_last(fake_cli, capsys, dirs):
    assert cli.main(["evals", "run"]) == 0
    out = capsys.readouterr().out
    assert "Triage labels: 100.0% (46 of 46 right)" in out
    assert "Warm but neutral follow-ups: 100.0% neutral of 24 judged" in out
    assert "Follow-ups (gap and one ask): 100.0% of 24 judged" in out
    assert "Contested scores: no contested scores yet" in out
    assert "evals spotcheck" in out
    assert len(runner.list_runs()) == 1


def test_evals_compare_returns_3_when_blocked(dirs, capsys):
    runner.save_run(run_with("20261209-100000", triage=90.0))
    runner.save_run(run_with("20261209-110000", triage=80.0))
    assert cli.main(["evals", "compare"]) == 3
    assert "BLOCKED" in capsys.readouterr().out


def test_evals_spotcheck_command_saves_agreement_to_the_run(dirs, capsys):
    run = judged_run()
    runner.save_run(run)
    path = runner.write_spotcheck(run)
    mark(path)
    assert cli.main(["evals", "spotcheck", str(path)]) == 0
    assert "10 of 10 marks" in capsys.readouterr().out
    assert runner.load_run(run["run_id"])["spot_check"]["agreement"] == 100.0
