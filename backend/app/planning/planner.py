"""The round planner: picks questions for one interview round and ties them to the company.

Input: the SessionSetup and the company brief. Output: a RoundPlan with the
questions in order, minutes for each and the rubric points the grader will
use later.

How it stays safe:
- The model only picks from the question bank (by id). It never rewrites a
  question. To tie a question to the company it may add a lead-in: one
  sentence stating one trusted fact, placed before the unchanged bank text.
  So the scenario and the rubric can never drift apart.
- The lead-in must cite one official, reputable or corroborated fact.
  Unverified facts are background only. Code checks every lead-in (fact,
  numbers, names, no claims about company plans) and drops it if it breaks
  a rule.
- The rubric is copied from the bank, never written by the model.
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
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.models import describe_error
from app.planning.bank import BankQuestion, QuestionBank, default_bank
from app.research.brief import CompanyBrief, Fact, _estimate, _extract_json, _reply_text, _was_cut_off
from app.research.sources import TRUSTED
from app.session.setup import RoundType, SessionSetup

log = logging.getLogger("mock_interviewer.planning")
token_log = logging.getLogger("mock_interviewer.tokens")

SHORT_SESSION = 25  # minutes; below this a round has 3-4 questions, otherwise 5-7
MIN_QUESTION_MINUTES = 3
MAX_LEAD_IN_WORDS = 25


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
    bank_text: str  # the exact bank question: what the grader uses
    lead_in: str | None = None  # one sentence of company context, or none
    text: str  # the full question as planned: lead-in plus bank text
    minutes: int
    rubric: list[str]  # what a strong answer covers, copied from the bank
    follow_ups: list[str]  # examples for the interviewer in step 1.3
    fact_used: str | None = None  # the fact the lead-in states, with its label

    @property
    def has_lead_in(self) -> bool:
        return bool(self.lead_in)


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
    lead_in: str | None = None
    fact_used: list[str] = Field(default_factory=list)
    minutes: float | None = None

    @field_validator("fact_used", mode="before")
    @classmethod
    def _one_or_many(cls, v):
        if v is None or v == "":
            return []
        return [v] if isinstance(v, str) else v


class _Draft(BaseModel):
    questions: list[_DraftQuestion]


SYSTEM_PROMPT = """You plan one mock interview round by picking questions from a question bank.

Rules:
1. Pick {low} to {high} questions from the bank list, each bank id at most once. Prefer questions that fit the company and role. Order them like a real interview: an easier opener first, the hardest in the middle.
2. Never change a bank question. Its text and its "strong answer" points are fixed.
3. For a question where a company fact makes it more relevant, you may add a "lead_in": ONE short sentence (at most {max_words} words) that states ONE fact from "Facts you may use". Put that fact's id in "fact_used". Otherwise leave "lead_in" empty.
4. The lead-in only states the fact. Never say the company wants, plans or will do anything. The bank question that follows talks about "your company".
5. Facts under "Background only" help you choose questions and must never appear in a lead-in. Never add facts, numbers or names that are not in the cited fact.
6. Suggest minutes for each question. All questions share {minutes} minutes.{round_rule}

Reply with JSON only, in exactly this shape:
{{"questions": [{{"bank_id": "ps-08", "lead_in": "One sentence stating fact F2.", "fact_used": "F2", "minutes": 5}}, {{"bank_id": "ps-01", "lead_in": "", "fact_used": "", "minutes": 4}}]}}"""

BEHAVIOURAL_RULE = ("\n7. This is a behavioural round: questions are about the candidate's own past, so never add "
                    "a lead-in. Only pick and order the questions, using the facts to choose what fits the role.")

RETRY_TEXT = ("Your last reply could not be used: {problems}. Reply again with JSON only, "
              "in exactly the shape described, following every rule.")


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[A-Za-z][\w\-'’]*")
# A lead-in states a fact. It must not claim what the company intends to do.
_INTENT = re.compile(
    r"\b(wants?|wanted|wishes|plans? to|planning|planned|will|intends?|is going to|considering|"
    r"exploring|aims? to|hopes? to|looking to|set to)\b", re.IGNORECASE)


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _names(text: str) -> set[str]:
    """Capitalised words that are not the first word of a sentence."""
    out = set()
    for sentence in re.split(r"(?<=[.?!])\s+", text.strip()):
        words = _WORD.findall(sentence)
        out |= {re.sub(r"['’]s$", "", w) for w in words[1:] if any(c.isupper() for c in w)}
    return out


def _same_word(a: str, b: str) -> bool:
    """India and Indian, Japan and Japanese, China and Chinese: simple word forms."""
    a, b = a.lower(), b.lower()
    if a == b:
        return True
    shorter = min(len(a), len(b))
    if shorter < 4:
        return False
    common = 0
    for x, y in zip(a, b):
        if x != y:
            break
        common += 1
    return common >= max(4, shorter - 1)


def _known_name(name: str, known_text: str) -> bool:
    words = {re.sub(r"['’]s$", "", w) for w in _WORD.findall(known_text)}
    return any(_same_word(name, w) for w in words)


class _Facts:
    """The brief's facts, split into those a lead-in may state and background."""

    def __init__(self, facts: list[Fact]):
        trusted = [f for f in facts if f.source_label in TRUSTED]
        background = [f for f in facts if f.source_label not in TRUSTED]
        self.usable = {f"F{i}": f for i, f in enumerate(trusted, 1)}
        self.background = {f"B{i}": f for i, f in enumerate(background, 1)}

    def prompt_block(self) -> str:
        if not self.usable and not self.background:
            return "No company facts are available, so leave every lead_in empty."
        lines = ["Facts you may use:"]
        lines += [f"{k} [{f.source_label}] {f.text}" for k, f in self.usable.items()] or ["(none)"]
        lines.append("Background only (never state these):")
        lines += [f"{k} {f.text}" for k, f in self.background.items()] or ["(none)"]
        return "\n".join(lines)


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
    return problems


def _lead_in_problem(q: _DraftQuestion, facts: _Facts, setup: SessionSetup) -> str | None:
    """Why a lead-in breaks a rule, or None if it can stay."""
    lead = q.lead_in.strip()
    if len(q.fact_used) != 1:
        return f"the lead-in for {q.bank_id} must cite exactly one fact"
    key = q.fact_used[0]
    if key in facts.background:
        return f"the lead-in for {q.bank_id} stated a background-only fact"
    if key not in facts.usable:
        return f"the lead-in for {q.bank_id} cited a fact that does not exist"
    if len(lead.split()) > MAX_LEAD_IN_WORDS:
        return f"the lead-in for {q.bank_id} was too long"
    if _INTENT.search(lead):
        return f"the lead-in for {q.bank_id} claimed what the company intends to do"
    fact = facts.usable[key].text
    extra = _numbers(lead) - _numbers(fact)
    if extra:
        return f"the lead-in for {q.bank_id} used a number not in the cited fact ({', '.join(sorted(extra))})"
    known = " ".join([fact, setup.company, setup.target_role, setup.seniority])
    unknown = sorted(n for n in _names(lead) if not _known_name(n, known))
    if unknown:
        return f"the lead-in for {q.bank_id} used a name not in the cited fact ({', '.join(unknown)})"
    return None


def _build_plan(setup: SessionSetup, draft: _Draft, pool: dict[str, BankQuestion], facts: _Facts,
                made_by: str, company_note: str | None) -> RoundPlan:
    notes = []
    minutes = fit_minutes([q.minutes for q in draft.questions], question_minutes(setup.length_minutes))
    questions = []
    for i, (q, mins) in enumerate(zip(draft.questions, minutes), 1):
        original = pool[q.bank_id]
        lead, fact_used = (q.lead_in or "").strip() or None, None
        if lead and setup.round_type == RoundType.BEHAVIOURAL:
            # Behavioural questions ask about the candidate's own past. Company
            # context would make them about a job the candidate never had.
            lead = None
        if lead:
            problem = _lead_in_problem(q, facts, setup)
            if problem:
                notes.append(f"Question {i}: {problem}, so it has no lead-in.")
                lead = None
            else:
                f = facts.usable[q.fact_used[0]]
                fact_used = f"{f.text} [{f.source_label}]"
        if lead and lead[-1] not in ".?!":
            lead += "."
        questions.append(PlannedQuestion(
            position=i, bank_id=original.id, bank_text=original.text, lead_in=lead,
            text=f"{lead} {original.text}" if lead else original.text, minutes=mins,
            rubric=list(original.strong_answer), follow_ups=list(original.follow_ups), fact_used=fact_used,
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

    round_rule = BEHAVIOURAL_RULE if setup.round_type == RoundType.BEHAVIOURAL else ""
    system = SYSTEM_PROMPT.format(low=low, high=high, max_words=MAX_LEAD_IN_WORDS,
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
            problems = ["it was cut off by the length limit; keep lead-ins short"]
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
    with_lead = sum(1 for q in plan.questions if q.has_lead_in)
    lines = [
        f"Round plan: {plan.round_type.label}, {plan.length_minutes} minutes "
        f"({plan.role}, {plan.seniority} at {plan.company})",
        f"Made by {plan.made_by}. {len(plan.questions)} questions ({with_lead} with a company lead-in), "
        f"{q_minutes} minutes of questions plus {plan.reserve_minutes} for the intro and wrap-up.",
    ]
    if plan.company_note:
        lines += ["", plan.company_note, "The round uses general questions for the role."]
    for q in plan.questions:
        lines += ["", f"{q.position}. [{q.minutes} min] ({q.bank_id}) {q.text}"]
        if q.lead_in:
            lines.append(f"   Lead-in fact: {q.fact_used}")
        lines.append("   Strong answer covers:")
        lines += [f"     - {p}" for p in q.rubric]
        lines.append("   Example follow-ups: " + " | ".join(q.follow_ups))
    if plan.notes:
        lines += ["", "Notes:"] + [f"  - {n}" for n in plan.notes]
    return "\n".join(lines)
