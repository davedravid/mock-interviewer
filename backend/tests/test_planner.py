"""The round planner, with a fake model. Costs nothing."""

import json

import pytest
from langchain_core.messages import AIMessage

from app.models import AllProvidersFailed
from app.planning.bank import load_bank
from app.planning.planner import (
    MIN_QUESTION_MINUTES,
    RoundPlan,
    _same_word,
    count_range,
    fallback_plan,
    fit_minutes,
    skill_tags,
    format_plan,
    plan_round,
    planner_node,
    question_minutes,
    reserve_minutes,
)
from app.research.brief import BriefPart, CompanyBrief, Fact
from app.session.setup import SessionSetup

BANK = load_bank()
PM = BANK.role("product_manager")


def setup(minutes=30, round_type="product_sense", session_id="session-1"):
    return SessionSetup(candidate_name="Test", target_role="Product Manager", company="Acme",
                        round_type=round_type, seniority="PM", length_minutes=minutes, session_id=session_id)


def fact(text, label, section="products"):
    return Fact(section=section, text=text, source_urls=["https://acme.com/x"], source_label=label)


BRIEF = CompanyBrief(
    company="Acme", role="Product Manager",
    company_part=BriefPart(status="ok", facts=[
        fact("Acme launched Acme Payouts in 2026.", "official"),                    # F1
        fact("Acme processes 200 million payments a year.", "reputable"),          # F2
        fact("Acme is an Indian fintech company for small merchants taking digital payments.", "corroborated"),  # F3
        fact("Acme is rumoured to be building a credit card.", "unverified"),       # B1
    ]),
    role_part=BriefPart(status="ok"),
)


class FakeChat:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.last_used = None

    def invoke(self, messages):
        self.calls.append(messages)
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        if isinstance(reply, Exception):
            raise reply
        return AIMessage(reply if isinstance(reply, str) else json.dumps(reply))


def q(bank_id, lead_in="", fact_used="", minutes=5, relevance=None):
    if relevance is None:
        relevance = "both are about payments" if lead_in else ""
    return {"bank_id": bank_id, "lead_in": lead_in, "fact_used": fact_used, "relevance": relevance,
            "minutes": minutes}


GOOD = {"questions": [q("ps-01"), q("ps-03"), q("ps-06"), q("ps-08"), q("ps-04"), q("ps-02")]}
REST = [q("ps-01"), q("ps-02"), q("ps-03"), q("ps-04"), q("ps-05")]  # five without ps-08


def run(reply_or_chat, s=None, brief=BRIEF):
    chat = reply_or_chat if isinstance(reply_or_chat, FakeChat) else FakeChat(reply_or_chat)
    return plan_round(s or setup(), brief, chat_factory=lambda: chat, bank=BANK), chat


def test_a_range_is_not_enough_the_model_must_pick_the_target_count():
    # Qwen kept picking the fewest allowed (5 of 5 to 7); a 30-minute round now asks for exactly 6.
    plan, chat = run(FakeChat({"questions": REST}, GOOD))
    assert "Pick exactly 6 questions" in chat.calls[0][0].content
    assert "it had 5 questions, it must have exactly 6" in chat.calls[1][-1].content
    assert len(plan.questions) == 6 and not plan.fallback


def with_lead(lead_in, fact_used="F2", bank_id="ps-25", relevance=None, s=None, brief=BRIEF):
    plan, chat = run({"questions": [q(bank_id, lead_in, fact_used, relevance=relevance), *REST]}, s, brief)
    return plan.questions[0], plan


# --- time ---------------------------------------------------------------------------------


@pytest.mark.parametrize("length", range(10, 91))
def test_every_allowed_count_fits_every_length(length):
    low, high = count_range(length)
    assert low <= high
    assert high * MIN_QUESTION_MINUTES <= question_minutes(length)
    assert reserve_minutes(length) + question_minutes(length) == length
    assert (low, high) in ([(3, 3), (3, 4)] if length < 25 else [(5, 7)])


@pytest.mark.parametrize("suggested,total", [
    ([5, 5, 5, 5, 5, 5], 25),
    ([20, 20, 20, 20, 20], 21),  # model asked for far too much
    ([None, None, None], 9),
    ([1, 1, 10], 20),
])
def test_fit_minutes_adds_up_exactly_and_respects_the_minimum(suggested, total):
    minutes = fit_minutes(suggested, total)
    assert sum(minutes) == total
    assert min(minutes) >= MIN_QUESTION_MINUTES


def test_plan_fits_the_time_limit():
    plan, _ = run(GOOD)
    assert plan.total_minutes <= 30
    assert sum(x.minutes for x in plan.questions) == question_minutes(30)
    assert not plan.fallback


def test_model_asking_for_too_much_time_is_scaled_down():
    plan, _ = run({"questions": [q(i, minutes=15) for i in ("ps-01", "ps-02", "ps-03", "ps-04", "ps-05", "ps-06")]})
    assert not plan.fallback
    assert plan.total_minutes <= 30


def test_short_session_gets_three_questions_of_at_least_three_minutes():
    plan, _ = run({"questions": REST[:3]}, setup(minutes=15))
    assert len(plan.questions) == 3
    assert all(x.minutes >= 3 for x in plan.questions)
    assert plan.total_minutes <= 15


def test_too_many_questions_for_a_short_session_is_retried():
    plan, chat = run(FakeChat(GOOD, {"questions": REST[:3]}), setup(minutes=15))
    assert len(chat.calls) == 2
    assert "it must have exactly 3" in chat.calls[1][-1].content
    assert len(plan.questions) == 3


# --- duplicates and other invalid replies ---------------------------------------------------


def test_duplicate_question_is_retried_without_resending_the_bad_reply():
    bad = {"questions": [q("ps-01", "DUPLICATE-MARKER", "F1"), q("ps-01"), q("ps-02"), q("ps-03"), q("ps-04")]}
    plan, chat = run(FakeChat(bad, GOOD))
    assert len(chat.calls) == 2
    retry = chat.calls[1]
    assert all("DUPLICATE-MARKER" not in str(m.content) for m in retry)
    assert "same bank id twice" in retry[-1].content
    ids = [x.bank_id for x in plan.questions]
    assert len(ids) == len(set(ids))


def test_unknown_or_other_round_ids_are_retried():
    bad = {"questions": [*REST[:4], q("bh-01")]}
    _, chat = run(FakeChat(bad, GOOD))
    assert "not in the bank list: bh-01" in chat.calls[1][-1].content


def test_round_plan_itself_rejects_duplicates():
    plan, _ = run(GOOD)
    data = plan.model_dump()
    data["questions"][1] = {**data["questions"][0], "position": 2}
    with pytest.raises(ValueError, match="repeats a question"):
        RoundPlan.model_validate(data)


# --- fallback ---------------------------------------------------------------------------------


@pytest.mark.parametrize("replies", [
    ("not json at all", "still not json"),
    ({"questions": []}, {"wrong": "shape"}),
    ({"questions": [q("ps-01"), q("ps-01")]}, {"questions": [q("zz-99")]}),
])
def test_invalid_twice_falls_back_to_the_bank(replies):
    plan, chat = run(FakeChat(*replies))
    assert len(chat.calls) == 2
    assert plan.fallback and plan.made_by == "question bank (fallback)"
    ids = [x.bank_id for x in plan.questions]
    assert len(ids) == len(set(ids))
    assert all(i.startswith("ps-") for i in ids)
    assert not any(x.has_lead_in for x in plan.questions)
    assert plan.total_minutes <= 30
    assert "could not plan the round" in plan.notes[-1]


def test_all_providers_down_falls_back_at_once_with_plain_reasons():
    err = AllProvidersFailed("planner", ["gemini:x: daily limit reached", "groq:y: tokens-per-minute limit"])
    plan, chat = run(FakeChat(err))
    assert len(chat.calls) == 1
    assert plan.fallback
    assert "daily limit reached" in plan.notes[-1] and "tokens-per-minute limit" in plan.notes[-1]


@pytest.mark.parametrize("minutes", [10, 15, 24, 25, 30, 45, 60, 90])
def test_fallback_fits_every_length(minutes):
    plan = fallback_plan(setup(minutes=minutes), BANK, "test")
    low, high = count_range(minutes)
    assert low <= len(plan.questions) <= high
    assert plan.total_minutes <= minutes


def test_fallback_is_the_same_for_the_same_session():
    a = fallback_plan(setup(session_id="abc"), BANK, "test")
    b = fallback_plan(setup(session_id="abc"), BANK, "test")
    assert [x.bank_id for x in a.questions] == [x.bank_id for x in b.questions]


# --- lead-ins ----------------------------------------------------------------------------------


def test_lead_in_goes_before_the_unchanged_bank_question():
    question, _ = with_lead("Acme processes 200 million payments a year.")
    bank_text = PM.get("ps-25").text
    assert question.bank_text == bank_text
    assert question.lead_in == "Acme processes 200 million payments a year."
    assert question.text == f"Acme processes 200 million payments a year. {bank_text}"
    assert question.fact_used == "Acme processes 200 million payments a year. [reputable]"
    assert question.rubric == PM.get("ps-25").strong_answer


def test_lead_in_without_a_full_stop_gets_one():
    question, _ = with_lead("Acme processes 200 million payments a year")
    assert question.text.startswith("Acme processes 200 million payments a year. You are building")


@pytest.mark.parametrize("lead_in,fact_used,reason", [
    ("Acme is rumoured to be building a credit card.", "B1", "background-only fact"),
    ("Acme processes 200 million payments a year.", "", "must cite exactly one fact"),
    ("Acme processes 200 million payments a year.", ["F1", "F2"], "must cite exactly one fact"),
    ("Acme processes 200 million payments a year.", "F9", "fact that does not exist"),
    ("Acme processes 300 million payments a year.", "F2", "number not in the cited fact (300)"),
    ("Acme processes 200 million payments a year with OpenAIPartnered tools.", "F2",
     "name not in the cited fact (OpenAIPartnered)"),
    ("Acme wants to add an AI voice assistant to its app.", "F2", "intends to do"),
    ("Acme is planning a voice product after processing 200 million payments.", "F2", "intends to do"),
    ("Acme processes 200 million payments a year " + "and more " * 15, "F2", "too long"),
])
def test_bad_lead_in_is_dropped_and_the_bank_question_stays(lead_in, fact_used, reason):
    question, plan = with_lead(lead_in, fact_used)
    assert question.lead_in is None
    assert question.text == PM.get("ps-25").text
    assert reason in plan.notes[0]


# The real facts and lead-ins from the 3 Dec Razorpay run.
RAZORPAY = CompanyBrief(
    company="Razorpay", role="Product Manager",
    company_part=BriefPart(status="ok", facts=[
        fact("Razorpay is an Indian fintech company providing payment gateway and business banking services.",
             "corroborated"),                                                                          # F1
        fact("The company provides payroll automation, tax payment solutions, and payment acceptance tools "
             "for businesses.", "reputable"),                                                          # F2
        fact("Razorpay's Product Managers are expected to understand technology to collaborate effectively "
             "with Engineering teams.", "official", "role_relevant"),                                 # F3
    ]),
    role_part=BriefPart(status="ok"),
)


def razorpay():
    return SessionSetup(candidate_name="Test", target_role="Product Manager", company="Razorpay",
                        round_type="product_sense", seniority="PM", length_minutes=30, session_id="s-rzp")


def test_unrelated_lead_in_before_the_marketplace_search_question_is_dropped():
    # The model called it relevant, but a fintech fact has nothing to do with search.
    question, plan = with_lead("Razorpay is an Indian fintech company providing payment services.", "F1",
                               bank_id="ps-21", relevance="company context", s=razorpay(), brief=RAZORPAY)
    assert question.lead_in is None
    assert question.text == PM.get("ps-21").text
    assert "unrelated to the question's topic" in plan.notes[0]


def test_unrelated_role_fact_before_the_voice_assistant_question_is_dropped():
    question, plan = with_lead("Razorpay's Product Managers collaborate effectively with Engineering teams.", "F3",
                               bank_id="ps-08", relevance="product work", s=razorpay(), brief=RAZORPAY)
    assert question.lead_in is None
    assert "unrelated to the question's topic" in plan.notes[0]


def test_related_payments_lead_in_before_the_shop_payments_question_stays():
    question, plan = with_lead("Razorpay provides payment acceptance tools for businesses.", "F2",
                               bank_id="ps-25", relevance="both are about accepting payments",
                               s=razorpay(), brief=RAZORPAY)
    assert question.lead_in == "Razorpay provides payment acceptance tools for businesses.", plan.notes


def test_lead_in_without_a_relevance_note_is_dropped():
    question, plan = with_lead("Acme processes 200 million payments a year.", "F2", relevance="")
    assert question.lead_in is None
    assert "did not say how its fact relates" in plan.notes[0]


def test_prompt_tells_the_planner_to_skip_unrelated_lead_ins():
    _, chat = run(GOOD)
    system = chat.calls[0][0].content
    assert "same topic as the question" in system and '"relevance"' in system


def test_name_from_a_word_form_of_the_cited_fact_is_fine():
    question, plan = with_lead("Acme is a fintech company serving merchants across India.", "F3")
    assert question.lead_in, plan.notes


def test_name_from_a_different_fact_is_not_allowed():
    question, plan = with_lead("Acme serves merchants across India.", "F2")
    assert question.lead_in is None
    assert "(India)" in plan.notes[0]


@pytest.mark.parametrize("a,b,same", [
    ("India", "Indian", True), ("Japan", "Japanese", True), ("China", "Chinese", True),
    ("Germany", "German", True), ("India", "Indonesia", False), ("Acme", "Acorn", False),
])
def test_simple_word_forms(a, b, same):
    assert _same_word(a, b) is same


def test_company_name_with_an_apostrophe_is_not_a_new_name():
    question, plan = with_lead("Acme's customers make 200 million payments a year.", "F2")
    assert question.lead_in, plan.notes


def test_behavioural_questions_never_get_a_lead_in():
    reply = {"questions": [q("bh-04", "Acme launched Acme Payouts in 2026.", "F1"),
                           q("bh-01"), q("bh-02"), q("bh-03"), q("bh-05"), q("bh-06")]}
    plan, chat = run(reply, setup(round_type="behavioural"))
    assert plan.questions[0].text == PM.get("bh-04").text
    assert not any(x.has_lead_in for x in plan.questions)
    assert "behavioural round" in chat.calls[0][0].content


def test_prompt_separates_usable_and_background_facts():
    _, chat = run(GOOD)
    prompt = chat.calls[0][1].content
    usable, background = prompt.split("Background only")
    assert "F1 [official] Acme launched Acme Payouts in 2026." in usable
    assert "credit card" not in usable
    assert "B1 Acme is rumoured to be building a credit card." in background


def test_prompt_lists_question_texts_with_skill_tags_and_the_lead_in_rules():
    _, chat = run(GOOD)
    user = chat.calls[0][1].content
    assert f"ps-01 [{', '.join(skill_tags(PM.get('ps-01')))}]: {PM.get('ps-01').text}" in user
    assert "Strong answer covers" not in user  # rubrics stay in the bank, the prompt stays small
    assert user.count("\nps-") == 30
    system = chat.calls[0][0].content
    assert "Never change a bank question" in system
    assert "Never say the company wants, plans or will do anything" in system


def test_extra_fields_from_the_model_are_ignored():
    reply = {"questions": [{**q("ps-01"), "text": "A reworded question.", "rubric": ["made up"]}, *GOOD["questions"][1:]]}
    plan, _ = run(reply)
    assert plan.questions[0].text == PM.get("ps-01").text
    assert plan.questions[0].rubric == PM.get("ps-01").strong_answer


# --- no research and wrong company ----------------------------------------------------------


def test_no_research_still_plans_a_generic_round():
    empty = CompanyBrief(company="Acme", role="PM", company_part=BriefPart(status="no_research"),
                         role_part=BriefPart(status="no_research"))
    plan, chat = run(GOOD, brief=empty)
    assert "No company facts are available" in chat.calls[0][1].content
    assert len(plan.questions) == 6


def test_wrong_company_shows_did_you_mean_and_uses_no_facts():
    wrong = CompanyBrief(company="Acme", role="PM",
                         company_part=BriefPart(status="wrong_company",
                                                note="No research found for Acme. Results were about Zenith. Did you mean that?"),
                         role_part=BriefPart(status="ok", facts=[fact("Zenith hires PMs.", "official", "role_relevant")]))
    plan, chat = run({"questions": [q("ps-01", "Zenith hires PMs.", "F1"), *GOOD["questions"][1:]]}, brief=wrong)
    assert "Zenith" not in chat.calls[0][1].content
    assert plan.questions[0].lead_in is None
    text = format_plan(plan)
    assert "Did you mean that?" in text and "general questions for the role" in text


# --- node and printing -------------------------------------------------------------------------


def test_planner_node_adds_the_plan_to_the_state(monkeypatch):
    from app.planning import planner
    monkeypatch.setattr(planner, "_default_chat_factory", lambda: FakeChat(GOOD))
    update = planner_node({"setup": setup(), "brief": BRIEF})
    assert RoundPlan.model_validate(update["plan"]).company == "Acme"
    # The interview graph passes plain dicts, since its state is JSON.
    update = planner_node({"setup": setup().model_dump(mode="json"), "brief": BRIEF.model_dump(mode="json")},
                          chat_factory=lambda: FakeChat(GOOD))
    assert len(update["plan"]["questions"]) == 6


def test_format_plan_shows_minutes_and_the_lead_in_fact():
    _, plan = with_lead("Acme processes 200 million payments a year.", "F2")
    out = format_plan(plan)
    assert "1 with a company lead-in" in out
    assert "(ps-25) Acme processes 200 million payments a year. You are building" in out
    assert "Lead-in fact: Acme processes 200 million payments a year. [reputable]" in out
    assert "plus 5 for the intro and wrap-up" in out
