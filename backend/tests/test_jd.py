"""Questions written from the job description, with a fake model."""

import base64
import json

from langchain_core.messages import AIMessage

from app.planning.bank import load_bank
from app.planning.jd import CASE_RUBRIC, DEPTH, STORY_RUBRIC, JDLines, add_jd_questions, jd_count, jd_slots
from app.planning.planner import fallback_plan, format_plan
from app.session.setup import SessionSetup, load_job_description
from app.web.session import setup_from_form

BANK = load_bank()

JD = """About the role
We are hiring a Product Manager for payments.
What you will do:
- Own checkout conversion for UPI and cards across web and app
- Run pricing experiments with the growth team
Must have
- 4+ years in product management
"""


def setup(round_type="product_sense", minutes=30, jd=JD, **kw):
    return SessionSetup(candidate_name="Sam", target_role="Product Manager", company="Acme",
                        round_type=round_type, seniority="PM", length_minutes=minutes, job_description=jd,
                        session_id="s-1", **kw)


def bank_plan(s):
    plan = fallback_plan(s, BANK, "test")
    plan.fallback = False  # stands in for a plan the model made
    return plan


class FakeChat:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.last_used = None

    def invoke(self, messages):
        self.calls.append(messages)
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        return AIMessage(reply if isinstance(reply, str) else json.dumps(reply))


GOOD = {"jd_line": "J2", "question": "Checkout conversion on UPI is flat. What would you change first on web and app, "
                                     "and what would you give up to do it?",
        "strong_answer": ["Finds where UPI checkout drops", "Picks one change with a reason", "Says what it costs"]}


def test_the_job_post_splits_into_citable_lines_and_headings():
    lines = JDLines(JD)
    text = lines.prompt_text()
    assert "## About the role" in text and "## What you will do:" in text and "## Must have" in text
    assert lines.cited("J2") == "J2: Own checkout conversion for UPI and cards across web and app"
    assert len(lines) == 4


def test_one_question_in_a_short_round_two_in_a_longer_one_and_never_the_first():
    assert [jd_count(n) for n in (1, 2, 3, 4, 6)] == [0, 1, 1, 2, 2]
    assert jd_slots(3, 1) == [1] and jd_slots(6, 2) == [1, 5] and jd_slots(2, 2) == [1]


def test_a_good_question_replaces_the_second_pick_with_its_rubric_and_line():
    s = setup()
    plan = bank_plan(s)
    old = plan.questions[1]
    chat = FakeChat({"questions": [GOOD, {**GOOD, "jd_line": "J3", "question": "How would you pick the first "
                                          "pricing experiments to run with the growth team?"}]})
    out = add_jd_questions(plan, s, lambda: chat)
    q = out.questions[1]
    assert q.kind == "jd" and q.bank_id == "jd-01" and q.text.startswith("Checkout conversion on UPI")
    assert q.minutes == old.minutes and q.position == old.position
    assert q.rubric == GOOD["strong_answer"] and q.jd_line.startswith("J2: Own checkout")
    assert out.questions[-1].kind == "jd" and out.questions[0].kind == "bank"
    assert "from the job description" in format_plan(out)
    assert "Product sense round" in chat.calls[0][0].content and DEPTH["standard"] in chat.calls[0][0].content


def test_an_invented_number_is_retried_then_the_bank_question_stays():
    s = setup(minutes=15)
    plan = bank_plan(s)
    before = [q.bank_id for q in plan.questions]
    bad = {**GOOD, "question": "Checkout conversion on UPI fell 12% last month. What would you change first?"}
    chat = FakeChat({"questions": [bad]})
    out = add_jd_questions(plan, s, lambda: chat)
    assert [q.bank_id for q in out.questions] == before and len(chat.calls) == 2
    assert "not in its cited line J2" in chat.calls[1][-1].content
    assert any("No questions were written from the job description" in n for n in out.notes)


def test_one_bad_question_of_two_keeps_the_good_one():
    s = setup()
    plan = bank_plan(s)
    bad = {"jd_line": "J9", "question": "What would you do about churn in the first week?"}
    out = add_jd_questions(plan, s, lambda: FakeChat({"questions": [GOOD, bad]}))
    assert [q.kind for q in out.questions].count("jd") == 1
    assert any("J9, which is not a job description line" in n for n in out.notes)


def test_a_thin_rubric_gets_the_round_default():
    s = setup(round_type="behavioural")
    plan = bank_plan(s)
    story = {"jd_line": "J3", "question": "Tell me about a time you ran pricing experiments with a growth team.",
             "strong_answer": ["good"]}
    out = add_jd_questions(plan, s, lambda: FakeChat({"questions": [story, story]}))
    assert out.questions[1].rubric == STORY_RUBRIC
    assert any("repeated another question" in n for n in out.notes)


def test_screening_no_jd_and_a_bank_fallback_are_left_alone():
    chat = FakeChat({"questions": [GOOD]})
    for s in (setup(jd=None), setup(round_type="screening")):
        plan = fallback_plan(s, BANK, "test")
        assert add_jd_questions(plan, s, lambda: chat) is plan
    s = setup()
    plan = fallback_plan(s, BANK, "test")
    add_jd_questions(plan, s, lambda: chat)
    assert chat.calls == [] and "job description was not used" in plan.notes[-1]


def test_tough_asks_for_a_constraint():
    s = setup(difficulty="tough")
    chat = FakeChat({"questions": [GOOD, GOOD]})
    add_jd_questions(bank_plan(s), s, lambda: chat)
    assert DEPTH["tough"] in chat.calls[0][0].content
    assert CASE_RUBRIC  # the case default exists for rounds that are not stories


def test_the_job_post_comes_from_pasted_text_or_a_file(tmp_path):
    assert load_job_description("  ") == (None, None)
    text, warning = load_job_description(JD)
    assert text.startswith("About the role") and warning is None
    f = tmp_path / "jd.txt"
    f.write_text(JD, encoding="utf-8")
    assert load_job_description(str(f))[0].startswith("About the role")
    assert "not found" in load_job_description(str(tmp_path / "missing.pdf"))[1]


def test_the_page_form_sends_the_job_post_and_the_difficulty():
    form = {"name": "Sam", "company": "Acme", "role": "Product Manager", "seniority": "PM", "round": "strategy",
            "minutes": "30", "jd_text": JD, "difficulty": "tough"}
    s = setup_from_form(form)
    assert s.has_jd and s.difficulty == "tough"
    form.pop("jd_text")
    form["jd"] = {"name": "post.txt", "data": base64.b64encode(JD.encode()).decode()}
    form["difficulty"] = "anything"
    s = setup_from_form(form)
    assert s.job_description.startswith("About the role") and s.difficulty == "standard"
