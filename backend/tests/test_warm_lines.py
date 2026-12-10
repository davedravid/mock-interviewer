"""Mic checks, warm but neutral lines and the interviewer's name in the intro (9 Dec)."""

import pytest

from app.interview import interviewer as say
from app.interview.graph import decide
from app.interview.triage import check_in_kind, code_triage
from test_interview_graph import PM, Session, make_setup

# --- mic checks ---------------------------------------------------------------------------------


@pytest.mark.parametrize("text,kind", [
    ("Can you hear me?", "hearing"),
    ("are you able to hear me", "hearing"),
    ("Hello? Am I audible?", "hearing"),
    ("Is my voice coming through?", "hearing"),
    ("hello", "hearing"),
    ("One second.", "wait"),
    ("Okay, give me a moment", "wait"),
    ("Um, just a minute please", "wait"),
    ("Hold on, let me think", "wait"),
    # real answers are not check_ins
    ("We cut load time by a minute on Android.", None),
    ("I would first check whether the tracking changed, can you hear the difference in the data", None),
    ("I would start with the users who churned last month.", None),
])
def test_check_in_kind(text, kind):
    assert check_in_kind(text) == kind


def test_a_long_answer_that_mentions_a_moment_is_an_answer():
    text = "Give me a moment to set the scene: we had a launch date we could not move and three teams involved"
    assert check_in_kind(text) is None and code_triage(text) is None


def test_a_mic_check_is_answered_then_the_interview_waits_with_no_counter_or_re_ask():
    s = Session()
    s.say("Sorry, are you able to hear me?", after=5)
    assert s.last()["kind"] == "acknowledge" and s.last()["text"] == say.HEARING_LINE
    assert s.last("candidate")["kind"] == "check_in"  # never graded: the grader only reads "answer" turns
    assert s.triage.calls == [] and s.interviewer.calls == []
    assert s.values["counters"] == {"follow_ups": 0, "nudges": 0, "reasks": 0, "clarifications": 0,
                                    "challenges": 0}
    assert s.waiting["type"] == "answer" and s.waiting["question_id"] == "ps-01"
    s.say("One second.", after=5)
    assert s.last()["text"] == say.WAIT_LINE
    assert [t["kind"] for t in s.turns].count("ask") == 1  # the question was never asked again


def test_a_mic_check_never_moves_on_even_over_time():
    args = dict(counters={"follow_ups": 2, "nudges": 1, "reasks": 1, "clarifications": 2}, abuse_count=0,
                active_seconds=29 * 60.0, question_seconds=999.0, question_minutes=5, length_minutes=30)
    assert decide("check_in", **args) == ("acknowledge", None)


def test_a_model_labelled_check_in_gets_the_general_reply():
    s = Session(["check_in"])
    s.say("Sorry, my network dropped for a bit, are you still there?")
    assert s.last()["kind"] == "acknowledge" and s.last()["text"] == say.CHECK_IN_LINE


# --- warm but neutral ---------------------------------------------------------------------------


def every_fixed_line():
    lines = [say.FALLBACK_FOLLOW_UP, say.FALLBACK_RESUME_FOLLOW_UP, say.FALLBACK_CLARIFY, say.TOO_LONG_PREFIX,
             say.OFF_TOPIC_PREFIX, say.CLARIFY_LIMIT_LINE, say.NUDGE_LINE, say.REDIRECT_LINE, say.END_EARLY_LINE,
             say.WRAP_UP_LINE, say.CLOSING_LINE, say.CLOSING_NONE_LINE, say.HEARING_LINE, say.WAIT_LINE,
             say.CHECK_IN_LINE, say.SKIP_LINE, *say.MOVE_ON_LINES]
    return lines


@pytest.mark.parametrize("line", every_fixed_line())
def test_every_fixed_line_is_neutral_and_short(line):
    assert say.guard_problem(line) is None


@pytest.mark.parametrize("line", [
    "Great, so you would start with the data. What would you check first?",
    "That makes sense. Who did you have to convince?",
    "Good, you mentioned the launch date. Who decided it?",
    "I like that you started with users. Which ones?",
    "Interesting, you moved the date. Why?",
    "Exactly, the Android drop. What next?",
    "That is not quite it. What did you decide?",
    "Solid example. What was the result?",
    "Fair point on cost. What would you cut?",
])
def test_judging_acknowledgements_are_dropped(line):
    assert say.guard_problem(line) == "it praised, judged or scored the answer"


@pytest.mark.parametrize("line", [
    "Thanks, so you would start with the Android drop. What would you check first there?",
    "Okay, you mentioned moving the launch date. Who did you have to convince?",
    "Good morning, let's begin.",
])
def test_warm_neutral_acknowledgements_pass(line):
    assert say.guard_problem(line, single_ask=True) is None


def test_the_follow_up_prompt_asks_for_a_neutral_acknowledgement():
    assert "acknowledgement" in say.FOLLOW_UP_TASK and "without judging" in say.FOLLOW_UP_TASK
    assert "never evaluate" in say.RULES


def test_move_on_lines_vary():
    assert len(set(say.MOVE_ON_LINES)) == len(say.MOVE_ON_LINES) >= 5


# --- the interviewer's name ----------------------------------------------------------------------


def test_the_intro_uses_the_interviewer_name_from_the_voice_page():
    s = Session(setup=make_setup(interviewer_name="Ananya"))
    assert s.turns[0]["text"].startswith("Hi Sam, I am Ananya. Thanks for making the time.")


def test_the_intro_without_a_name_still_greets_warmly():
    s = Session()
    assert s.turns[0]["text"].startswith("Hi Sam. Thanks for making the time.")
    assert s.turns[1]["text"] == PM.get("ps-01").text


def test_a_yes_or_no_question_joined_on_with_and_counts_as_a_second_ask():
    assert say.two_asks("What was the final result and were any quality issues observed?")
    assert not say.two_asks("Thanks, you mentioned the launch. What would you cut first and why?")


def test_a_follow_up_that_copies_the_prompt_example_is_never_used():
    from test_interview_graph import Chat

    chat = Chat(fn=lambda m: "Thanks, so you would start with the Android drop. Who are the voters you mean?")
    q = {"bank_id": "ps-01", "text": PM.get("ps-01").text, "rubric": list(PM.get("ps-01").strong_answer),
         "round_type": "product_sense", "kind": "bank"}
    text, who = say.follow_up_line(q, [], "I would help first time voters find their booth.", [], lambda: chat)
    assert (text, who) == (say.FALLBACK_FOLLOW_UP, "fallback")
