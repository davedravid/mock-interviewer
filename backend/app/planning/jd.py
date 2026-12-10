"""Questions written from the job description.

When the candidate gives the job post, the planner swaps one or two of its
picks for questions written from it: one line of the post (a responsibility,
a problem the team owns, a must-have skill) becomes one question in the
style of the round. The rules that keep resume questions honest apply here
too: every name and number must come from the cited line, and a question
that breaks a rule is dropped, so the bank pick it would replace stays.

The screening round never gets one: it is the recruiter's short call.
"""

from __future__ import annotations

import logging
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.planning.planner import (
    PlannedQuestion, ResumeLines, RoundPlan, _ask, _BULLET, _known_text, _resume_problem, _estimate,
)
from app.session.setup import RoundType, SessionSetup

log = logging.getLogger("mock_interviewer.planning")
token_log = logging.getLogger("mock_interviewer.tokens")

MAX_JD_QUESTION_WORDS = 45
MAX_JD_CHARS = 6000
MAX_RUBRIC_POINTS = 4
MAX_RUBRIC_WORDS = 25

JD_PROMPT = """You write {n} interview question(s) from a job description, for a {round} round.

Rules:
1. Each question is about ONE line of the job description below: a responsibility, a problem the team owns or a must-have skill. Put that line's id (like "J4") in "jd_line". Pick the lines that matter most for doing this job well, and use a different line for each question. Lines starting with ## are headings and cannot be cited.
2. {round_rule}
3. Make it hard and specific to this job. {depth}
4. One question, at most {max_words} words, speaking to the candidate as "you". Ask one thing only.
5. Use only names, products and numbers from the line you cite. Never invent a metric, a number, a product or a company detail. If the line has no number, the question has none.
6. In "strong_answer", write 3 short points a strong answer covers (at most {rubric_words} words each).

Reply with JSON only, in exactly this shape:
{{"questions": [{{"jd_line": "J4", "question": "...", "strong_answer": ["...", "...", "..."]}}]}}"""

ROUND_RULES = {
    RoundType.BEHAVIOURAL: "This is a behavioural round: ask about a real time in the candidate's past when they did this "
                           "kind of work (\"Tell me about a time you ...\"). Never ask about a future plan.",
    RoundType.EXPERIENCE: "This is a resume deep-dive: ask them to walk through past work of their own that comes "
                          "closest to this need. Never ask about a future plan.",
    RoundType.PRODUCT_SENSE: "This is a product sense round: ask them to design or improve something this role would own.",
    RoundType.METRICS_ANALYTICS: "This is a metrics round: ask how they would measure, diagnose or set a goal for "
                                 "something this role owns.",
    RoundType.STRATEGY: "This is a strategy round: ask where to play, what to prioritise or what to stop in the area "
                        "this role owns.",
    RoundType.EXECUTION: "This is an execution round: ask how they would ship, unblock or make a hard trade-off on "
                         "work this role owns.",
}

DEPTH = {
    "standard": "It should make them reason about a trade-off, a risk or how they would know it worked, not recite a "
                "process.",
    "tough": "Add one real constraint this kind of job faces, like a much smaller team, a fixed launch date, a cut "
             "budget or two teams that disagree, and make them choose. Put no number in the constraint.",
}

STORY_RUBRIC = [
    "Picks a real situation close to this need, not a general one",
    "Is clear about their own part and the hardest decision",
    "Explains the trade-off they made and why",
    "Gives the result, with numbers where there are any",
]
CASE_RUBRIC = [
    "Answers for the real work of this role, not in general",
    "Makes a clear choice and says why it beats the alternatives",
    "Names the biggest risk or trade-off",
    "Says how they would know it worked",
]


class JDLines(ResumeLines):
    """The job post split into lines the model can cite, J1 to Jn."""

    PREFIX = "J"
    MAX_CHARS = MAX_JD_CHARS

    @staticmethod
    def _is_heading(line: str, next_line: str) -> bool:
        # "Responsibilities:", "What you will do", "ABOUT US": short lines with no full stop.
        if line.endswith(":"):
            return True
        letters = [c for c in line if c.isalpha()]
        if len(letters) >= 3 and all(c.isupper() for c in letters):
            return True
        short = len(line.split()) <= 5 and line[-1] not in ".!?,;" and line[0].isupper()
        return short and (bool(_BULLET.match(next_line)) or next_line[:1].isupper())


class _JDDraftQuestion(BaseModel):
    jd_line: str = ""
    question: str = Field(min_length=5)
    strong_answer: list[str] = Field(default_factory=list)

    @field_validator("jd_line", mode="before")
    @classmethod
    def _line_id(cls, v):
        if isinstance(v, list):
            v = v[0] if len(v) == 1 else ""
        v = str(v or "").strip().upper()
        return f"J{v}" if v.isdigit() else v

    @field_validator("strong_answer", mode="before")
    @classmethod
    def _points(cls, v):
        if v is None or v == "":
            return []
        return [v] if isinstance(v, str) else v


class _JDDraft(BaseModel):
    questions: list[_JDDraftQuestion]


def jd_count(n_questions: int) -> int:
    """How many questions come from the job post: one in a short round, two in a longer one."""
    if n_questions < 2:
        return 0
    return 1 if n_questions <= 3 else 2


def jd_slots(n_questions: int, k: int) -> list[int]:
    """Which plan positions (0 based) the job post questions take. The first question stays a bank question."""
    if k <= 0:
        return []
    if k == 1:
        return [1]
    return [1, n_questions - 1] if n_questions - 1 > 1 else [1]


def _rubric(points: list[str], round_type: RoundType) -> list[str]:
    clean = [" ".join(str(p).split()) for p in points if str(p).strip()]
    if 2 <= len(clean) <= MAX_RUBRIC_POINTS and all(len(p.split()) <= MAX_RUBRIC_WORDS for p in clean):
        return clean
    return list(STORY_RUBRIC if round_type in (RoundType.BEHAVIOURAL, RoundType.EXPERIENCE) else CASE_RUBRIC)


def _message(setup: SessionSetup, lines: JDLines) -> str:
    return (f"Role: {setup.target_role} ({setup.seniority}) at {setup.company}\n\n"
            f"Job description (lines starting with ## are headings and cannot be cited):\n{lines.prompt_text()}")


def add_jd_questions(plan: RoundPlan, setup: SessionSetup, chat_factory) -> RoundPlan:
    """Swap one or two of the plan's questions for questions written from the job post.

    Anything that goes wrong leaves the plan as it was, with a note saying why.
    """
    if not setup.has_jd or setup.round_type == RoundType.SCREENING:
        return plan
    if plan.fallback:
        plan.notes.append("The job description was not used: the round came straight from the bank.")
        return plan
    lines = JDLines(setup.job_description)
    k = min(jd_count(len(plan.questions)), len(lines))
    if k == 0:
        plan.notes.append("The job description was not used: it had no lines to ask about.")
        return plan
    rule = ROUND_RULES.get(setup.round_type, ROUND_RULES[RoundType.PRODUCT_SENSE])
    system = JD_PROMPT.format(n=k, round=setup.round_type.label, round_rule=rule, depth=DEPTH[setup.difficulty],
                              max_words=MAX_JD_QUESTION_WORDS, rubric_words=MAX_RUBRIC_WORDS)
    base = [SystemMessage(system), HumanMessage(_message(setup, lines))]
    token_log.info("jd prompt ~%d tokens, %d job post lines", _estimate(system + base[1].content), len(lines))
    known = _known_text(setup)

    def build(data: Any, who: str):
        try:
            draft = _JDDraft.model_validate(data)
        except ValidationError:
            return None, ["it was not valid JSON in the required shape"]
        good, problems, seen = [], [], set()
        for i, q in enumerate(draft.questions[:k], 1):
            # The resume checks, pointed at the job post: names and numbers from the cited line only.
            problem = _resume_problem(q, lines, known, MAX_JD_QUESTION_WORDS, cite=q.jd_line,
                                      what="job description line")
            if problem is None and (q.jd_line in seen or q.question.strip().lower() in seen):
                problem = "it repeated another question's line"
            if problem:
                problems.append(f"question {i}: {problem}")
                continue
            seen.update({q.jd_line, q.question.strip().lower()})
            good.append(q)
        if not good:
            return None, problems or ["it wrote no questions"]
        return (good, problems), []

    result, reasons = _ask(chat_factory, base, build)
    if result is None:
        plan.notes.append(f"No questions were written from the job description ({'; '.join(reasons) or 'no reply'}).")
        return plan
    good, dropped = result
    for slot, (i, q) in zip(jd_slots(len(plan.questions), len(good)), enumerate(good, 1)):
        old = plan.questions[slot]
        text = " ".join(q.question.split())
        plan.questions[slot] = PlannedQuestion(
            position=old.position, bank_id=f"jd-{i:02d}", kind="jd", bank_text=text, text=text, minutes=old.minutes,
            rubric=_rubric(q.strong_answer, setup.round_type), follow_ups=[], jd_line=lines.cited(q.jd_line))
        plan.notes.append(f"Question {old.position} is written from the job description ({q.jd_line}).")
    for d in dropped:
        plan.notes.append(f"Job description {d}, so a bank question stays.")
    return plan
