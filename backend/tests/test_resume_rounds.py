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

# Laid out like a PDF resume: headings, bullets and a bullet wrapped over two lines.
RESUME = """Sam Rivera
Product Manager
Streamly - Jan 2024 – Present
● Launched Streamly Rooms, a video meeting product, now used
by 4 enterprise clients
● Led a team of 12 engineers and 2 designers
Product Analyst
Shopwise - Mar 2021 – Dec 2023
● Cut checkout drop-off by 18% with a one-page checkout
● Built a support ticket dashboard in SQL"""

LINES = resume_lines(RESUME)  # R1 name, R2 to R5 bullets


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
    rq("R2", "Walk me through how you launched Streamly Rooms and won 4 enterprise clients."),
    rq("R3", "How did you lead the team of 12 engineers through your biggest trade-off?"),
    rq("R4", "At Shopwise, how did the one-page checkout cut drop-off by 18%?"),
    rq("R5", "Why did you build the support ticket dashboard, and what changed because of it?"),
    rq("R2", "What was the hardest decision in launching Streamly Rooms as Product Manager?"),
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
    assert first.resume_line == "R2: Launched Streamly Rooms, a video meeting product, now used by 4 enterprise clients"
    assert first.rubric == PM.resume_question.strong_answer
    assert first.bank_text == first.text == GOOD_EXPERIENCE["questions"][0]["question"]
    assert plan.total_minutes == plan.length_minutes


def test_resume_items_join_wrapped_lines_and_keep_their_job_heading():
    assert list(LINES.items) == ["R1", "R2", "R3", "R4", "R5"]
    assert LINES["R2"].text.endswith("now used by 4 enterprise clients")
    assert LINES["R2"].heading == "Product Manager | Streamly - Jan 2024 – Present"
    assert LINES["R4"].heading == "Product Analyst | Shopwise - Mar 2021 – Dec 2023"
    prompt = LINES.prompt_text()
    assert "## Shopwise - Mar 2021 – Dec 2023" in prompt and "R4: Cut checkout" in prompt


@pytest.mark.parametrize("question,reason", [
    ("Walk me through how Streamly Rooms grew to 40 enterprise clients.", "number not in its cited line R2"),
    # 12 is true elsewhere in the resume, but not on the cited line.
    ("How did you launch Streamly Rooms with 12 engineers?", "number not in its cited line R2 (12)"),
    ("Tell me how you launched Streamly Rooms against Zoomly.", "name not in its cited line R2"),
    ("Netflix asked for Streamly Rooms; how did you respond?", "name not in its cited line R2"),
    # Shopwise is in the resume, but under a different job.
    ("How did Streamly Rooms build on your Shopwise work?", "name not in its cited line R2 (Shopwise)"),
    ("Walk me through how you launched Streamly Rooms.", None),
    ("At Streamly, how did you launch Rooms?", None),  # the employer comes from the job heading
    ("Regarding Streamly Rooms, how did you pick your first clients?", None),  # a starter, not a name
])
def test_invented_names_and_numbers_are_caught_and_replaced(question, reason):
    reply = {"questions": [rq("R2", question), *GOOD_EXPERIENCE["questions"][1:]]}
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
                           rq("R5", "Walk me through how you hired your first designers."),
                           *GOOD_EXPERIENCE["questions"][1:4]]}
    plan, _ = run(reply)
    assert [q.kind for q in plan.questions[:2]] == ["bank", "bank"]
    assert "not a resume line" in plan.notes[0]
    assert "does not mention anything from its cited line R5" in plan.notes[1]


BYJUS_RESUME = """Customer Insights Specialist
BYJU’S - The Learning App - Jan 2021 – Nov 2022
● Conducted 90+ planning sessions, 100+ user interviews across beta releases;
synthesized insights into sprint backlog.
● Defined MVP requirements and tracked release health for 4 beta launches.
● Partnered with PMs and engineering for roadmap co-planning and retrospective
reporting."""

BYJUS_REAL_CASE = ("At BYJU’S, you conducted 100+ user interviews. How did you synthesize these insights into "
                   "actionable sprint backlog items, and what was the impact on the 4 beta launches you tracked?")


def test_real_case_4_beta_launches_from_another_bullet_is_caught():
    # From the live run on 2 December: "4 beta launches" is true, but it is on
    # the next bullet (R2), not the one the question cited (R1).
    s = setup(resume=BYJUS_RESUME)
    lines = resume_lines(BYJUS_RESUME)
    assert "4 beta launches" in lines["R2"].text and "4" not in lines["R1"].text
    others = [rq("R3", "How did you co-plan the roadmap with the PMs and engineering?"),
              rq("R2", "How did you define the MVP requirements for the 4 beta launches?"),
              rq("R1", "Which of the 100+ user interviews changed the sprint backlog most?"),
              rq("R3", "What did your retrospective reporting change for the engineering team?")]
    plan, _ = run({"questions": [rq("R1", BYJUS_REAL_CASE), *others]}, s)
    assert plan.questions[0].kind == "bank"
    assert "number not in its cited line R1 (4)" in plan.notes[0]
    assert [q.kind for q in plan.questions[1:]] == ["resume"] * 4  # BYJU'S comes from the job heading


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
    assert "R2: Launched Streamly Rooms" in user
    assert "Facts you may use" not in user + system
    assert "from the line you cite or the ## heading above it" in system
    assert "never invent" in system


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
    rq("R2", "Can you tell me more about Streamly Rooms and who uses it?"),
    rq("R4", "What did the one-page checkout at Shopwise change for buyers?"),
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
    reply = {"questions": [rq("R2", "How did Streamly Rooms win 9 clients?"), PROBES["questions"][1]]}
    plan, _ = run(reply, setup("screening", minutes=20))
    assert plan.questions[1].kind == "bank" and "number not in its cited line R2 (9)" in plan.notes[0]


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
