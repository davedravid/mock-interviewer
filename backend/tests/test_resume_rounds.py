"""Experience and screening rounds, built from the resume, with a fake model."""

import json

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError

from app.planning.bank import load_bank
from app.planning.planner import (
    RESUME_REQUIRED,
    ResumeRequiredError,
    count_range,
    fallback_plan,
    format_plan,
    min_minutes,
    plan_round,
    probe_range,
    question_minutes,
    resume_lines,
)
from app.session.setup import RoundType, SessionSetup

BANK = load_bank()
PM = BANK.role("product_manager")

RESUME = """Sam Rivera
Product Manager, Streamly (2024 - now)
Launched Streamly Rooms, a video meeting product, now used by 4 enterprise clients
Led a team of 12 engineers and 2 designers
Product Analyst, Shopwise (2021 - 2024)
Cut checkout drop-off by 18% with a one-page checkout
Built a support ticket dashboard in SQL"""

LINES = resume_lines(RESUME)  # R1 to R7


def setup(round_type="experience", minutes=30, resume=RESUME, **kw):
    return SessionSetup(candidate_name="Sam", target_role="Product Manager", company="Acme",
                        round_type=round_type, seniority="PM", length_minutes=minutes,
                        resume_text=resume, resume_source="pasted text" if resume else "none",
                        session_id="s-1", **kw)


class FakeChat:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.last_used = None

    def invoke(self, messages):
        self.calls.append(messages)
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        return AIMessage(reply if isinstance(reply, str) else json.dumps(reply))


def rq(line, question, minutes=5):
    return {"resume_line": line, "question": question, "minutes": minutes}


GOOD_EXPERIENCE = {"questions": [
    rq("R3", "Walk me through how you launched Streamly Rooms and won 4 enterprise clients."),
    rq("R4", "How did you lead the team of 12 engineers through your biggest trade-off?"),
    rq("R6", "Tell me how the one-page checkout cut drop-off by 18%."),
    rq("R7", "Why did you build the support ticket dashboard, and what changed because of it?"),
    rq("R2", "What was the hardest decision in your time as Product Manager at Streamly?"),
]}


def run(reply, s=None):
    chat = reply if isinstance(reply, FakeChat) else FakeChat(reply)
    return plan_round(s or setup(), None, chat_factory=lambda: chat, bank=BANK), chat


# --- experience ---------------------------------------------------------------------------


def test_experience_questions_cite_resume_lines_and_use_the_fixed_rubric():
    plan, _ = run(GOOD_EXPERIENCE)
    assert not plan.fallback and not plan.notes
    assert [q.kind for q in plan.questions] == ["resume"] * 5
    first = plan.questions[0]
    assert first.resume_line == f"R3: {LINES['R3']}"
    assert first.rubric == PM.resume_question.strong_answer
    assert first.bank_text == first.text == GOOD_EXPERIENCE["questions"][0]["question"]
    assert plan.total_minutes == plan.length_minutes


@pytest.mark.parametrize("question,reason", [
    ("Walk me through how Streamly Rooms grew to 40 enterprise clients.", "number not in the resume"),
    ("Tell me how you launched Streamly Rooms against Zoomly.", "name not in the resume"),
    ("Netflix asked for Streamly Rooms; how did you respond?", "name not in the resume"),
    ("Walk me through how you launched Streamly Rooms.", None),
    ("Regarding Streamly Rooms, how did you pick your first clients?", None),  # a starter, not a name
])
def test_invented_names_and_numbers_are_caught_and_replaced(question, reason):
    reply = {"questions": [rq("R3", question), *GOOD_EXPERIENCE["questions"][1:]]}
    plan, _ = run(reply)
    first = plan.questions[0]
    if reason is None:
        assert first.kind == "resume" and not plan.notes
    else:
        assert first.kind == "bank" and first.bank_id.startswith("bh-")
        assert first.rubric == PM.get(first.bank_id).strong_answer
        assert reason in plan.notes[0] and "behavioural bank" in plan.notes[0]


def test_a_question_citing_a_missing_or_unrelated_line_is_replaced():
    reply = {"questions": [rq("R99", "Walk me through how you launched Streamly Rooms."),
                           rq("R7", "Walk me through how you launched Streamly Rooms with 4 clients."),
                           *GOOD_EXPERIENCE["questions"][1:4]]}
    plan, _ = run(reply)
    assert [q.kind for q in plan.questions[:2]] == ["bank", "bank"]
    assert "not a resume line" in plan.notes[0]
    assert "does not mention anything from its cited line R7" in plan.notes[1]


def test_replacements_never_repeat():
    bad = rq("R3", "How did Zoomly react?")
    plan, _ = run({"questions": [bad] * 5})
    ids = [q.bank_id for q in plan.questions]
    assert len(set(ids)) == 5 and all(i.startswith("bh-") for i in ids)


def test_no_resume_blocks_the_experience_round():
    with pytest.raises(ValidationError, match="experience round needs a resume"):
        setup(resume=None)
    with pytest.raises(ValidationError, match="experience round needs a resume"):
        SessionSetup.from_inputs(candidate_name="Sam", target_role="PM", company="Acme",
                                 round_type="experience", seniority="PM")


def test_plan_round_refuses_experience_without_resume_before_any_model_call():
    s = setup().model_copy(update={"resume_text": None})
    chat = FakeChat(GOOD_EXPERIENCE)
    with pytest.raises(ResumeRequiredError, match="needs a resume"):
        plan_round(s, None, chat_factory=lambda: chat, bank=BANK)
    assert chat.calls == []
    assert "--resume" in RESUME_REQUIRED


def test_experience_prompt_has_the_resume_and_no_company_facts():
    _, chat = run(GOOD_EXPERIENCE)
    system, user = chat.calls[0][0].content, chat.calls[0][1].content
    assert "R3: Launched Streamly Rooms" in user
    assert "Facts you may use" not in user + system
    assert "Never invent" in system


def test_wrong_count_retries_then_falls_back_to_behavioural():
    plan, chat = run(FakeChat({"questions": GOOD_EXPERIENCE["questions"][:2]}, "not json"))
    assert len(chat.calls) == 2
    assert plan.fallback and all(q.bank_id.startswith("bh-") for q in plan.questions)
    assert plan.round_type == RoundType.EXPERIENCE


def test_experience_fallback_is_behavioural():
    plan = fallback_plan(setup(), BANK, "test")
    assert all(q.bank_id.startswith("bh-") for q in plan.questions)


# --- screening ----------------------------------------------------------------------------


PROBES = {"questions": [
    rq("R3", "Can you tell me more about Streamly Rooms and who uses it?"),
    rq("R5", "What did you work on as a Product Analyst at Shopwise?"),
]}


def test_screening_has_the_openers_in_order_plus_probes():
    plan, _ = run(PROBES, setup("screening", minutes=20))
    kinds = [q.kind for q in plan.questions]
    assert kinds == ["opener", "resume", "resume", "opener", "opener", "opener"]
    openers = [q.text for q in plan.questions if q.kind == "opener"]
    assert openers == [q.text for q in PM.screening_openers]
    assert plan.questions[0].rubric == PM.screening_openers[0].strong_answer
    assert all(q.minutes >= 2 for q in plan.questions)
    assert plan.total_minutes == 20


def test_screening_without_resume_is_openers_only_and_calls_no_model():
    chat = FakeChat(PROBES)
    plan = plan_round(setup("screening", minutes=20, resume=None), None, chat_factory=lambda: chat, bank=BANK)
    assert [q.kind for q in plan.questions] == ["opener"] * 4
    assert chat.calls == [] and "No resume" in plan.notes[0]


def test_screening_probe_with_invented_detail_is_replaced():
    reply = {"questions": [rq("R3", "How did Streamly Rooms win 9 clients?"), PROBES["questions"][1]]}
    plan, _ = run(reply, setup("screening", minutes=20))
    assert plan.questions[1].kind == "bank" and "number not in the resume" in plan.notes[0]


def test_screening_fallback_is_the_openers():
    plan, _ = run(FakeChat("nope", "still nope"), setup("screening", minutes=20))
    assert plan.fallback and [q.kind for q in plan.questions] == ["opener"] * 4


def test_format_plan_shows_the_resume_line():
    plan, _ = run(GOOD_EXPERIENCE)
    out = format_plan(plan)
    assert "from the resume" in out and "Resume line R3:" in out


# --- time ---------------------------------------------------------------------------------


@pytest.mark.parametrize("round_type", list(RoundType))
@pytest.mark.parametrize("length", range(10, 91))
def test_counts_fit_every_length_for_every_round(round_type, length):
    low, high = count_range(length, round_type)
    assert 1 <= low <= high
    assert high * min_minutes(round_type) <= question_minutes(length)
    if round_type == RoundType.EXPERIENCE:
        assert high <= 6
    if round_type == RoundType.SCREENING:
        assert low == 4 and high <= 7


def test_screening_at_20_minutes_has_room_for_2_or_3_probes():
    assert question_minutes(20) == 17
    assert probe_range(20) == (2, 3)


@pytest.mark.parametrize("length", [10, 15, 20, 30, 45, 60, 90])
@pytest.mark.parametrize("round_type", ["experience", "screening"])
def test_fallback_fits_every_length(length, round_type):
    plan = fallback_plan(setup(round_type, minutes=length), BANK, "test")
    assert plan.total_minutes <= length


# --- privacy ------------------------------------------------------------------------------


def test_the_resume_never_reaches_a_search(monkeypatch):
    import inspect

    import app.research.search as search
    from app.research.brief import build_brief

    def no_search(*a, **k):
        raise AssertionError("a search was made")

    monkeypatch.setattr(search.TavilySearcher, "search", no_search)
    monkeypatch.setattr(search, "default_searcher", no_search)
    for rt in ("experience", "screening"):
        run(GOOD_EXPERIENCE if rt == "experience" else PROBES, setup(rt, minutes=30 if rt == "experience" else 20))
    # The brief is built from the company and role only. It has no way to take a resume.
    assert not any("resume" in p for p in inspect.signature(build_brief).parameters)
