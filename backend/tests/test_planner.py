"""The round planner, with a fake model. Costs nothing."""

import json

import pytest
from langchain_core.messages import AIMessage

from app.models import AllProvidersFailed
from app.planning.bank import load_bank
from app.planning.planner import (
    MIN_QUESTION_MINUTES,
    RoundPlan,
    count_range,
    fallback_plan,
    fit_minutes,
    format_plan,
    plan_round,
    planner_node,
    question_minutes,
    reserve_minutes,
)
from app.research.brief import BriefPart, CompanyBrief, Fact
from app.session.setup import SessionSetup

BANK = load_bank()


def setup(minutes=30, round_type="product_sense", session_id="session-1"):
    return SessionSetup(candidate_name="Test", target_role="Product Manager", company="Acme",
                        round_type=round_type, seniority="PM", length_minutes=minutes, session_id=session_id)


def fact(text, label, section="products"):
    return Fact(section=section, text=text, source_urls=["https://acme.com/x"], source_label=label)


BRIEF = CompanyBrief(
    company="Acme", role="Product Manager",
    company_part=BriefPart(status="ok", facts=[
        fact("Acme launched Acme Payouts in 2026.", "official"),            # F1
        fact("Acme processes 200 million payments a year.", "reputable"),   # F2
        fact("Acme is rumoured to be building a credit card.", "unverified"),  # B1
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


def q(bank_id, text="", minutes=5, facts_used=()):
    return {"bank_id": bank_id, "text": text, "minutes": minutes, "facts_used": list(facts_used)}


GOOD = {"questions": [q("ps-01"), q("ps-03"), q("ps-06"), q("ps-08"), q("ps-04"), q("ps-02")]}


def run(reply_or_chat, s=None, brief=BRIEF):
    chat = reply_or_chat if isinstance(reply_or_chat, FakeChat) else FakeChat(reply_or_chat)
    return plan_round(s or setup(), brief, chat_factory=lambda: chat, bank=BANK), chat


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
    reply = {"questions": [q(i, minutes=15) for i in ("ps-01", "ps-02", "ps-03", "ps-04", "ps-05")]}
    plan, _ = run(reply)
    assert plan.total_minutes <= 30


def test_short_session_gets_three_or_four_questions_of_at_least_three_minutes():
    reply = {"questions": [q("ps-01"), q("ps-02"), q("ps-03"), q("ps-04")]}
    plan, _ = run(reply, setup(minutes=15))
    assert len(plan.questions) == 4
    assert all(x.minutes >= 3 for x in plan.questions)
    assert plan.total_minutes <= 15


def test_too_many_questions_for_a_short_session_is_retried():
    plan, chat = run(FakeChat(GOOD, {"questions": [q("ps-01"), q("ps-02"), q("ps-03")]}), setup(minutes=15))
    assert len(chat.calls) == 2
    assert "it must have 3 to 4" in chat.calls[1][-1].content
    assert len(plan.questions) == 3


# --- duplicates and other invalid replies ---------------------------------------------------


def test_duplicate_question_is_retried_without_resending_the_bad_reply():
    bad = {"questions": [q("ps-01", "DUPLICATE-MARKER"), q("ps-01"), q("ps-02"), q("ps-03"), q("ps-04")]}
    plan, chat = run(FakeChat(bad, GOOD))
    assert len(chat.calls) == 2
    retry = chat.calls[1]
    assert all("DUPLICATE-MARKER" not in str(m.content) for m in retry)
    assert "same bank id twice" in retry[-1].content
    ids = [x.bank_id for x in plan.questions]
    assert len(ids) == len(set(ids))


def test_same_text_under_two_ids_is_retried():
    bad = {"questions": [q("ps-01", "Same words."), q("ps-02", "Same words."), q("ps-03"), q("ps-04"), q("ps-05")]}
    _, chat = run(FakeChat(bad, GOOD))
    assert "same text" in chat.calls[1][-1].content


def test_unknown_or_other_round_ids_are_retried():
    bad = {"questions": [q("ps-01"), q("ps-02"), q("ps-03"), q("ps-04"), q("bh-01")]}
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


# --- facts in questions ------------------------------------------------------------------------


def test_trusted_fact_can_be_used_in_a_question():
    text = "Acme processes 200 million payments a year. How would you redesign one part of checkout, and for whom?"
    reply = {"questions": [q("ps-01", text, facts_used=["F2"]), *GOOD["questions"][1:]]}
    plan, _ = run(reply)
    first = plan.questions[0]
    assert first.adapted and first.text == text
    assert first.facts_used == ["Acme processes 200 million payments a year. [reputable]"]


def test_unverified_fact_in_a_question_reverts_to_bank_wording():
    text = "Acme may launch a credit card. Who should it be for?"
    reply = {"questions": [q("ps-01", text, facts_used=["B1"]), *GOOD["questions"][1:]]}
    plan, _ = run(reply)
    first = plan.questions[0]
    assert not first.adapted
    assert first.text == BANK.get("ps-01").text
    assert "background-only fact" in plan.notes[0]


def test_made_up_number_reverts_to_bank_wording():
    text = "Acme has 75 million users. How would you redesign one part of the app, and for whom?"
    reply = {"questions": [q("ps-01", text), *GOOD["questions"][1:]]}
    plan, _ = run(reply)
    assert not plan.questions[0].adapted
    assert "number not found in a trusted fact (75)" in plan.notes[0]


def test_made_up_name_reverts_to_bank_wording():
    text = "Acme wants an OpenAIPartnered routine feature. How would you help people working from home?"
    reply = {"questions": [q("ps-05", text, facts_used=["F1"]), *GOOD["questions"][:5]]}
    plan, _ = run(reply)
    assert not plan.questions[0].adapted
    assert "name not found in a cited fact (OpenAIPartnered)" in plan.notes[0]


def test_names_from_a_cited_fact_are_fine():
    text = "Acme just launched Acme Payouts. Design something that helps first-time Payouts users."
    reply = {"questions": [q("ps-02", text, facts_used=["F1"]), *GOOD["questions"][:5]]}
    plan, _ = run(reply)
    assert plan.questions[0].adapted


def test_company_name_with_an_apostrophe_is_not_a_new_name():
    text = "A grocery store owner uses Acme's payments. They want software to cut food waste. What would you build first?"
    reply = {"questions": [q("ps-03", text, facts_used=["F1"]), q("ps-01"), q("ps-02"), q("ps-04"), q("ps-05")]}
    plan, _ = run(reply)
    assert plan.questions[0].adapted, plan.notes


def test_behavioural_questions_are_never_adapted():
    reply = {"questions": [q("bh-04", "Tell me about a time you said no to a senior stakeholder at Acme.",
                             facts_used=["F1"]),
                           q("bh-01"), q("bh-02"), q("bh-03"), q("bh-05")]}
    plan, chat = run(reply, setup(round_type="behavioural"))
    assert plan.questions[0].text == BANK.get("bh-04").text
    assert not any(x.adapted for x in plan.questions)
    assert "behavioural round" in chat.calls[0][0].content


def test_prompt_separates_usable_and_background_facts():
    _, chat = run(GOOD)
    prompt = chat.calls[0][1].content
    usable, background = prompt.split("Background only")
    assert "F1 [official] Acme launched Acme Payouts in 2026." in usable
    assert "credit card" not in usable
    assert "B1 Acme is rumoured to be building a credit card." in background


def test_rewording_without_a_fact_keeps_the_bank_wording():
    reply = {"questions": [q("ps-01", "Name a product you use weekly that annoys you. What would you redesign?"),
                           *GOOD["questions"][1:]]}
    plan, _ = run(reply)
    assert not plan.questions[0].adapted
    assert plan.questions[0].text == BANK.get("ps-01").text
    assert plan.notes == []


def test_model_sees_the_rubric_it_must_keep():
    _, chat = run(GOOD)
    assert "Strong answer covers: Names a specific user group" in chat.calls[0][1].content
    assert "Never swap the scenario" in chat.calls[0][0].content


def test_rubric_comes_from_the_bank_not_the_model():
    reply = {"questions": [{**q("ps-01"), "rubric": ["made up point"]}, *GOOD["questions"][1:]]}
    plan, _ = run(reply)
    assert plan.questions[0].rubric == BANK.get("ps-01").strong_answer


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
    plan, chat = run(GOOD, brief=wrong)
    assert "Zenith" not in chat.calls[0][1].content
    text = format_plan(plan)
    assert "Did you mean that?" in text and "general questions for the role" in text


# --- node and printing -------------------------------------------------------------------------


def test_planner_node_adds_the_plan_to_the_state(monkeypatch):
    from app.planning import planner
    monkeypatch.setattr(planner, "_default_chat_factory", lambda: FakeChat(GOOD))
    update = planner_node({"setup": setup(), "brief": BRIEF})
    assert isinstance(update["plan"], RoundPlan)


def test_format_plan_shows_minutes_and_adaptation():
    text = "Acme launched Acme Payouts in 2026. Design something for first-time Payouts users."
    reply = {"questions": [q("ps-02", text, facts_used=["F1"]), *GOOD["questions"][:5]]}
    plan, _ = run(reply)
    out = format_plan(plan)
    assert "(adapted from ps-02)" in out
    assert "Uses: Acme launched Acme Payouts in 2026. [official]" in out
    assert "plus 5 for the intro and wrap-up" in out
