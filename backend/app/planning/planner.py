"""The round planner: picks and adapts questions for one interview round.

Input: the SessionSetup and the company brief. Output: a RoundPlan with the
questions in order, minutes for each and the rubric points the grader will
use later.

How it stays safe:
- The model only picks from the question bank (by id) and may reword a
  question for the company. It never writes the rubric: that is copied from
  the bank, so grading stays consistent.
- Only official, reputable or corroborated facts may appear inside a
  question. Unverified facts are shown as background only. Code checks each
  adapted question and puts it back to the bank wording if it breaks the rule.
- Code does the time arithmetic, so the plan always fits the session.
- If the reply is unusable, the model gets one retry. If that also fails,
  questions are picked straight from the bank.
"""

from __future__ import annotations

import logging
import random
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import traceable
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.models import describe_error
from app.planning.bank import BankQuestion, QuestionBank, default_bank
from app.research.brief import CompanyBrief, Fact, _estimate, _extract_json, _reply_text, _was_cut_off
from app.research.sources import TRUSTED
from app.session.setup import RoundType, SessionSetup

log = logging.getLogger("mock_interviewer.planning")
token_log = logging.getLogger("mock_interviewer.tokens")

SHORT_SESSION = 25  # minutes; below this a round has 3-4 questions, otherwise 5-7
MIN_QUESTION_MINUTES = 3
MAX_QUESTION_WORDS = 40


# --- time arithmetic ------------------------------------------------------------


def reserve_minutes(length: int) -> int:
    """Minutes kept back for the intro and the wrap-up: about a sixth."""
    return max(1, length // 6)


def question_minutes(length: int) -> int:
    return length - reserve_minutes(length)


def count_range(length: int) -> tuple[int, int]:
    """How many questions a session of this length can hold."""
    low, high = (3, 4) if length < SHORT_SESSION else (5, 7)
    high = min(high, question_minutes(length) // MIN_QUESTION_MINUTES)
    return low, max(low, high)


def default_count(length: int) -> int:
    low, high = count_range(length)
    return min(high, max(low, question_minutes(length) // 4))


def fit_minutes(suggested: list[float | None], total: int, minimum: int = MIN_QUESTION_MINUTES) -> list[int]:
    """Whole minutes per question that add up to exactly `total`.

    Every question gets the minimum first. The rest is shared in proportion
    to what the model suggested (equal shares when it suggested nothing).
    """
    n = len(suggested)
    if n == 0:
        return []
    weights = [s if isinstance(s, (int, float)) and s > 0 else 1.0 for s in suggested]
    extra = max(0, total - minimum * n)
    raw = [extra * w / sum(weights) for w in weights]
    base = [int(r) for r in raw]
    left = extra - sum(base)
    for i in sorted(range(n), key=lambda i: raw[i] - base[i], reverse=True)[:left]:
        base[i] += 1
    return [minimum + b for b in base]


# --- the plan ---------------------------------------------------------------------


class PlannedQuestion(BaseModel):
    position: int
    bank_id: str
    text: str
    adapted: bool  # reworded for the company or role
    minutes: int
    rubric: list[str]  # what a strong answer covers, copied from the bank
    follow_ups: list[str]  # examples for the interviewer in step 1.3
    facts_used: list[str] = Field(default_factory=list)  # the facts stated in the question


class RoundPlan(BaseModel):
    company: str
    role: str
    seniority: str
    round_type: RoundType
    length_minutes: int
    reserve_minutes: int  # intro and wrap-up
    questions: list[PlannedQuestion]
    made_by: str  # a model label, or "question bank (fallback)"
    fallback: bool = False
    notes: list[str] = Field(default_factory=list)
    company_note: str | None = None  # for example the "Did you mean" message

    @model_validator(mode="after")
    def _check(self) -> "RoundPlan":
        ids = [q.bank_id for q in self.questions]
        if len(set(ids)) != len(ids):
            raise ValueError("the plan repeats a question")
        texts = [_norm(q.text) for q in self.questions]
        if len(set(texts)) != len(texts):
            raise ValueError("two questions in the plan have the same text")
        low, high = count_range(self.length_minutes)
        if not low <= len(self.questions) <= high:
            raise ValueError(f"the plan has {len(self.questions)} questions, expected {low} to {high}")
        if any(q.minutes < MIN_QUESTION_MINUTES for q in self.questions):
            raise ValueError("a question has too little time")
        if self.total_minutes > self.length_minutes:
            raise ValueError("the plan is longer than the session")
        return self

    @property
    def total_minutes(self) -> int:
        return sum(q.minutes for q in self.questions) + self.reserve_minutes


# --- what the model must return -----------------------------------------------------


class _DraftQuestion(BaseModel):
    bank_id: str
    text: str = ""
    minutes: float | None = None
    facts_used: list[str] = Field(default_factory=list)


class _Draft(BaseModel):
    questions: list[_DraftQuestion]


SYSTEM_PROMPT = """You plan one mock interview round. Pick questions from the question bank and adapt them to the company and role.

Rules:
1. Pick {low} to {high} questions from the bank list, each bank id at most once. Prefer questions that fit the company and role. Order them like a real interview: an easier opener first, the hardest in the middle.
2. Each bank question lists what a strong answer covers. That list is fixed and will be used for grading, so every point must still fit your question.
3. Adapting means adding company context to the SAME scenario, for example naming the company or one of its products. Never swap the scenario for a different one (a question about waiting for a train must stay about waiting for a train). At most {max_words} words per question.
4. If you do not use a fact from "Facts you may use", copy the bank text exactly. Put the ids of facts you used in "facts_used". Facts under "Background only" help you choose and must never be stated in a question.
5. Never add facts, numbers or names that are not in those facts or in the bank question.
6. Suggest minutes for each question. All questions share {minutes} minutes.{round_rule}

Reply with JSON only, in exactly this shape:
{{"questions": [{{"bank_id": "ps-03", "text": "The question as you would ask it.", "minutes": 5, "facts_used": ["F2"]}}]}}"""

RETRY_TEXT = ("Your last reply could not be used: {problems}. Reply again with JSON only, "
              "in exactly the shape described, following every rule.")


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


class _Facts:
    """The brief's facts, split into those a question may state and background."""

    def __init__(self, facts: list[Fact]):
        trusted = [f for f in facts if f.source_label in TRUSTED]
        background = [f for f in facts if f.source_label not in TRUSTED]
        self.usable = {f"F{i}": f for i, f in enumerate(trusted, 1)}
        self.background = {f"B{i}": f for i, f in enumerate(background, 1)}

    def prompt_block(self) -> str:
        if not self.usable and not self.background:
            return "No company facts are available. Do not mention anything specific about the company."
        lines = ["Facts you may use:"]
        lines += [f"{k} [{f.source_label}] {f.text}" for k, f in self.usable.items()] or ["(none)"]
        lines.append("Background only (never state these in a question):")
        lines += [f"{k} {f.text}" for k, f in self.background.items()] or ["(none)"]
        return "\n".join(lines)

    def allowed_numbers(self) -> set[str]:
        out: set[str] = set()
        for f in self.usable.values():
            out |= _numbers(f.text)
        return out


def _user_message(setup: SessionSetup, pool: list[BankQuestion], facts: _Facts) -> str:
    bank = "\n".join(f"{q.id}: {q.text}\n  Strong answer covers: {'; '.join(q.strong_answer)}" for q in pool)
    return (
        f"Role: {setup.target_role} ({setup.seniority}) at {setup.company}\n"
        f"Round: {setup.round_type.label}, {setup.length_minutes} minutes\n\n"
        f"Question bank:\n{bank}\n\n{facts.prompt_block()}"
    )


# --- checking the model's reply ------------------------------------------------------


def _problems(draft: _Draft, pool: dict[str, BankQuestion], length: int) -> list[str]:
    """Reasons the whole reply is unusable. Empty means it can be used."""
    problems = []
    low, high = count_range(length)
    if not low <= len(draft.questions) <= high:
        problems.append(f"it had {len(draft.questions)} questions, it must have {low} to {high}")
    ids = [q.bank_id for q in draft.questions]
    unknown = [i for i in ids if i not in pool]
    if unknown:
        problems.append(f"these ids are not in the bank list: {', '.join(unknown)}")
    if len(set(ids)) != len(ids):
        problems.append("it used the same bank id twice")
    texts = [_norm(q.text or pool[q.bank_id].text) for q in draft.questions if q.bank_id in pool]
    if len(set(texts)) != len(texts):
        problems.append("two questions had the same text")
    return problems


_WORD = re.compile(r"[A-Za-z][\w\-'’]*")


def _names(text: str) -> set[str]:
    """Capitalised words that are not the first word of a sentence."""
    out = set()
    for sentence in re.split(r"(?<=[.?!])\s+", text.strip()):
        words = _WORD.findall(sentence)
        out |= {re.sub(r"['’]s$", "", w) for w in words[1:] if any(c.isupper() for c in w)}
    return out


def _fact_problem(q: _DraftQuestion, original: BankQuestion, facts: _Facts, setup: SessionSetup) -> str | None:
    """Why an adapted question breaks the fact rule, or None if it is fine."""
    cited = set(q.facts_used)
    if cited & set(facts.background):
        return f"{q.bank_id} stated a background-only fact"
    if cited - set(facts.usable):
        return f"{q.bank_id} cited a fact that does not exist"
    extra = _numbers(q.text) - _numbers(original.text) - facts.allowed_numbers()
    if extra:
        return f"{q.bank_id} used a number not found in a trusted fact ({', '.join(sorted(extra))})"
    known = " ".join([original.text, setup.company, setup.target_role, setup.seniority,
                      *(facts.usable[k].text for k in cited)]).lower()
    unknown = sorted(n for n in _names(q.text) if n.lower() not in known)
    if unknown:
        return f"{q.bank_id} used a name not found in a cited fact ({', '.join(unknown)})"
    if len(q.text.split()) > MAX_QUESTION_WORDS * 1.5:
        return f"{q.bank_id} was too long"
    return None


def _build_plan(setup: SessionSetup, draft: _Draft, pool: dict[str, BankQuestion], facts: _Facts,
                made_by: str, company_note: str | None) -> RoundPlan:
    notes = []
    minutes = fit_minutes([q.minutes for q in draft.questions], question_minutes(setup.length_minutes))
    questions = []
    for i, (q, mins) in enumerate(zip(draft.questions, minutes), 1):
        original = pool[q.bank_id]
        text = q.text.strip() or original.text
        adapted = _norm(text) != _norm(original.text)
        used = [k for k in q.facts_used if k in facts.usable]
        if adapted and setup.round_type == RoundType.BEHAVIOURAL:
            # Behavioural questions ask about the candidate's own past. Putting
            # the company in them would ask about a job they never had.
            text, adapted, used = original.text, False, []
        if adapted:
            problem = _fact_problem(q, original, facts, setup)
            if problem:
                notes.append(f"Question {i}: {problem}, so it uses the bank wording.")
                text, adapted, used = original.text, False, []
            elif not used:
                # Reworded without any company fact: nothing gained, so keep
                # the tested bank wording.
                text, adapted = original.text, False
        questions.append(PlannedQuestion(
            position=i, bank_id=original.id, text=text, adapted=adapted, minutes=mins,
            rubric=list(original.strong_answer), follow_ups=list(original.follow_ups),
            facts_used=[f"{facts.usable[k].text} [{facts.usable[k].source_label}]" for k in used],
        ))
    return RoundPlan(
        company=setup.company, role=setup.target_role, seniority=setup.seniority, round_type=setup.round_type,
        length_minutes=setup.length_minutes, reserve_minutes=reserve_minutes(setup.length_minutes),
        questions=questions, made_by=made_by, notes=notes, company_note=company_note,
    )


def fallback_plan(setup: SessionSetup, bank: QuestionBank, reason: str,
                  company_note: str | None = None) -> RoundPlan:
    """Pick questions straight from the bank, with equal time each.

    The pick is random but repeatable: the same session always gets the same
    questions, which makes a resumed session and the tests predictable.
    """
    pool = bank.for_round(setup.round_type)
    n = min(default_count(setup.length_minutes), len(pool))
    picked = random.Random(setup.session_id).sample(pool, n)
    draft = _Draft(questions=[_DraftQuestion(bank_id=q.id) for q in picked])
    plan = _build_plan(setup, draft, {q.id: q for q in pool}, _Facts([]), "question bank (fallback)", company_note)
    plan.fallback = True
    plan.notes.append(f"The model could not plan the round ({reason}), so questions come straight from the bank.")
    return plan


# --- asking the model ------------------------------------------------------------------


def _company_facts(brief: CompanyBrief | None) -> tuple[list[Fact], str | None]:
    """Facts the planner may see, plus a note when the research was about someone else."""
    if brief is None:
        return [], None
    for part in (brief.company_part, brief.role_part):
        if part.status == "wrong_company":
            return [], part.note
    return brief.facts, None


def _default_chat_factory():
    from app.models import get_chat

    return get_chat("planner", json_mode=True)


@traceable(name="plan_round")
def plan_round(setup: SessionSetup, brief: CompanyBrief | None, *, chat_factory=None,
               bank: QuestionBank | None = None) -> RoundPlan:
    bank = bank or default_bank()
    chat_factory = chat_factory or _default_chat_factory
    facts_list, company_note = _company_facts(brief)
    facts = _Facts(facts_list)
    pool_list = bank.for_round(setup.round_type)
    pool = {q.id: q for q in pool_list}
    low, high = count_range(setup.length_minutes)

    round_rule = ("\n7. This is a behavioural round: questions are about the candidate's own past, so copy "
                  "every bank text exactly. Only pick and order them, using the facts to choose what fits the role."
                  if setup.round_type == RoundType.BEHAVIOURAL else "")
    system = SYSTEM_PROMPT.format(low=low, high=high, max_words=MAX_QUESTION_WORDS,
                                  minutes=question_minutes(setup.length_minutes), round_rule=round_rule)
    base = [SystemMessage(system), HumanMessage(_user_message(setup, pool_list, facts))]
    token_log.info("plan prompt ~%d tokens, %d bank questions, %d usable and %d background facts",
                   _estimate(system + base[1].content), len(pool_list), len(facts.usable), len(facts.background))

    chat = chat_factory()
    messages = base
    reasons: list[str] = []
    for attempt in range(2):
        try:
            reply = chat.invoke(messages)
        except Exception as exc:  # noqa: BLE001
            inner = getattr(exc, "reasons", None)
            reasons.extend(inner if inner else [describe_error(exc)])
            break
        used = getattr(chat, "last_used", None)
        who = used.label() if used is not None else "model"
        if _was_cut_off(reply):
            problems = ["it was cut off by the length limit; keep questions shorter"]
        else:
            try:
                draft = _Draft.model_validate(_extract_json(_reply_text(reply)))
                problems = _problems(draft, pool, setup.length_minutes)
            except (ValueError, ValidationError):
                problems = ["it was not valid JSON in the required shape"]
        if not problems:
            try:
                return _build_plan(setup, draft, pool, facts, who, company_note)
            except ValidationError as exc:
                problems = [e["msg"] for e in exc.errors()]
        reasons.append(f"{who}: {'; '.join(problems)}")
        log.warning("plan attempt %d: %s: %s", attempt + 1, who, "; ".join(problems))
        messages = base + [HumanMessage(RETRY_TEXT.format(problems="; ".join(problems)))]
    return fallback_plan(setup, bank, "; ".join(reasons) or "no reply", company_note)


def planner_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph node: reads setup and brief from the state, adds the plan.

    The graph itself is built in step 1.3.
    """
    return {"plan": plan_round(state["setup"], state.get("brief"))}


# --- printing ---------------------------------------------------------------------------


def format_plan(plan: RoundPlan) -> str:
    q_minutes = plan.total_minutes - plan.reserve_minutes
    lines = [
        f"Round plan: {plan.round_type.label}, {plan.length_minutes} minutes "
        f"({plan.role}, {plan.seniority} at {plan.company})",
        f"Made by {plan.made_by}. {len(plan.questions)} questions, {q_minutes} minutes of questions "
        f"plus {plan.reserve_minutes} for the intro and wrap-up.",
    ]
    if plan.company_note:
        lines += ["", plan.company_note, "The round uses general questions for the role."]
    for q in plan.questions:
        how = f"adapted from {q.bank_id}" if q.adapted else q.bank_id
        lines += ["", f"{q.position}. [{q.minutes} min] ({how}) {q.text}"]
        for fact in q.facts_used:
            lines.append(f"   Uses: {fact}")
        lines.append("   Strong answer covers:")
        lines += [f"     - {p}" for p in q.rubric]
        lines.append("   Example follow-ups: " + " | ".join(q.follow_ups))
    if plan.notes:
        lines += ["", "Notes:"] + [f"  - {n}" for n in plan.notes]
    return "\n".join(lines)
