"""The round planner: picks questions for one interview round and ties them to the company.

Input: the SessionSetup and the company brief. Output: a RoundPlan with the
questions in order, minutes for each and the rubric points the grader will
use later.

Three kinds of round:
- Bank rounds (product sense, metrics, behavioural, strategy, execution).
  The model only picks from the question bank (by id). It never rewrites a
  question. To tie a question to the company it may add a lead-in: one
  sentence stating one trusted fact, placed before the unchanged bank text.
  Code checks every lead-in and drops it if it breaks a rule.
- Experience (resume deep-dive). The model writes questions from resume
  lines, each citing the line it came from. Code checks every name and
  number against the resume, the role and the company. A question that
  fails is replaced from the behavioural bank. Needs a resume.
- Screening. Four fixed openers from the bank plus 2 or 3 short resume
  probes, written and checked the same way. No resume means openers only.

Always:
- The rubric is copied from the bank, never written by the model.
- Code does the time arithmetic, so the plan always fits the session.
- If the reply is unusable, the model gets one retry. If that also fails,
  questions come straight from the bank.
- The resume goes only to the planner model, never to a search.
"""

from __future__ import annotations

import logging
import random
import re
from typing import Any, Callable, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import traceable
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from app.memory.skills import TAGS, question_skills
from app.models import describe_error
from app.planning.bank import BankQuestion, QuestionBank, RoleBank, default_bank
from app.research.brief import CompanyBrief, Fact, _estimate, _extract_json, _reply_text, _was_cut_off
from app.research.sources import TRUSTED
from app.session.setup import RoundType, SessionSetup

log = logging.getLogger("mock_interviewer.planning")
token_log = logging.getLogger("mock_interviewer.tokens")

SHORT_SESSION = 25  # minutes; below this a round has 3-4 questions, otherwise 5-7
MIN_QUESTION_MINUTES = 3
SCREENING_MIN_MINUTES = 2  # screening questions are short
MAX_LEAD_IN_WORDS = 25
MAX_RESUME_QUESTION_WORDS = 45
MAX_EXPERIENCE_QUESTIONS = 6
MAX_SCREENING_QUESTIONS = 7
MAX_RESUME_CHARS = 6000  # about 1,500 tokens; longer resumes are cut at a line end

RESUME_REQUIRED = "The experience round needs a resume. Pass --resume or pick another round type."


class ResumeRequiredError(ValueError):
    """The experience round was asked for without a resume."""


# --- time arithmetic ------------------------------------------------------------


def reserve_minutes(length: int) -> int:
    """Minutes kept back for the intro and the wrap-up: about a sixth."""
    return max(1, length // 6)


def question_minutes(length: int) -> int:
    return length - reserve_minutes(length)


def min_minutes(round_type: RoundType | None = None) -> int:
    return SCREENING_MIN_MINUTES if round_type == RoundType.SCREENING else MIN_QUESTION_MINUTES


def count_range(length: int, round_type: RoundType | None = None) -> tuple[int, int]:
    """How many questions a session of this length can hold."""
    qm = question_minutes(length)
    if round_type == RoundType.SCREENING:
        low = 4  # the four openers
        return low, max(low, min(MAX_SCREENING_QUESTIONS, qm // SCREENING_MIN_MINUTES))
    low, high = (3, 4) if length < SHORT_SESSION else (5, 7)
    high = max(low, min(high, qm // MIN_QUESTION_MINUTES))
    if round_type == RoundType.EXPERIENCE:
        high = min(high, MAX_EXPERIENCE_QUESTIONS)
        low = min(max(low, 4), high)
    return low, high


def default_count(length: int, round_type: RoundType | None = None) -> int:
    low, high = count_range(length, round_type)
    return min(high, max(low, question_minutes(length) // 4))


def probe_range(length: int) -> tuple[int, int]:
    """How many resume probes a screening round has room for, after the openers."""
    room = count_range(length, RoundType.SCREENING)[1] - 4
    return min(2, room), min(3, room)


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
    bank_id: str  # a bank id, rq-01 and up from the resume, jd-01 and up from the job description
    kind: Literal["bank", "opener", "resume", "jd"] = "bank"
    bank_text: str  # the exact question the grader uses
    lead_in: str | None = None  # one sentence of company context, or none
    text: str  # the full question as planned: lead-in plus bank text
    minutes: int
    rubric: list[str]  # what a strong answer covers, copied from the bank
    follow_ups: list[str]  # examples for the interviewer in step 1.3
    fact_used: str | None = None  # the fact the lead-in states, with its label
    resume_line: str | None = None  # for resume questions: "R7: the line it came from"
    jd_line: str | None = None  # for job description questions: "J4: the line it came from"
    targets: list[str] = Field(default_factory=list)  # weak skills from memory that this question tests

    @property
    def has_lead_in(self) -> bool:
        return bool(self.lead_in)


class RoundPlan(BaseModel):
    company: str
    role: str
    role_id: str = "product_manager"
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
        low, high = count_range(self.length_minutes, self.round_type)
        if not low <= len(self.questions) <= high:
            raise ValueError(f"the plan has {len(self.questions)} questions, expected {low} to {high}")
        if any(q.minutes < min_minutes(self.round_type) for q in self.questions):
            raise ValueError("a question has too little time")
        if self.total_minutes > self.length_minutes:
            raise ValueError("the plan is longer than the session")
        return self

    @property
    def total_minutes(self) -> int:
        return sum(q.minutes for q in self.questions) + self.reserve_minutes


def _bank_item(q: BankQuestion, position: int, minutes: int, kind: str = "bank") -> PlannedQuestion:
    return PlannedQuestion(position=position, bank_id=q.id, kind=kind, bank_text=q.text, text=q.text,
                           minutes=minutes, rubric=list(q.strong_answer), follow_ups=list(q.follow_ups))


def _new_plan(setup: SessionSetup, questions: list[PlannedQuestion], made_by: str,
              notes: list[str] | None = None, company_note: str | None = None, fallback: bool = False) -> RoundPlan:
    return RoundPlan(
        company=setup.company, role=setup.target_role, role_id=setup.role_id, seniority=setup.seniority,
        round_type=setup.round_type, length_minutes=setup.length_minutes,
        reserve_minutes=reserve_minutes(setup.length_minutes), questions=questions, made_by=made_by,
        fallback=fallback, notes=notes or [], company_note=company_note,
    )


# --- what the model must return -----------------------------------------------------


class _DraftQuestion(BaseModel):
    bank_id: str
    lead_in: str | None = None
    fact_used: list[str] = Field(default_factory=list)
    relevance: str | None = None  # how the fact links to the question topic; empty means no lead-in
    minutes: float | None = None

    @field_validator("fact_used", mode="before")
    @classmethod
    def _one_or_many(cls, v):
        if v is None or v == "":
            return []
        return [v] if isinstance(v, str) else v


class _Draft(BaseModel):
    questions: list[_DraftQuestion]


class _ResumeDraftQuestion(BaseModel):
    resume_line: str = ""
    question: str = Field(min_length=5)
    minutes: float | None = None

    @field_validator("resume_line", mode="before")
    @classmethod
    def _line_id(cls, v):
        if isinstance(v, list):
            v = v[0] if len(v) == 1 else ""
        v = str(v or "").strip().upper()
        return f"R{v}" if v.isdigit() else v


class _ResumeDraft(BaseModel):
    questions: list[_ResumeDraftQuestion]


SYSTEM_PROMPT = """You plan one mock interview round by picking questions from a question bank.

Rules:
1. Pick exactly {target} questions from the bank list, each bank id at most once. Prefer questions that fit the company and role{jd_hint}. {order_rule}
2. Never change a bank question. Its text is fixed.
3. Only add a "lead_in" when a company fact is about the same topic as the question (for example a payments fact before a payments question). A lead-in is ONE short sentence (at most {max_words} words) that states ONE fact from "Facts you may use". Put that fact's id in "fact_used" and say in "relevance" which topic the fact and the question share. If no fact is about the question's topic, leave "lead_in", "fact_used" and "relevance" empty and use the bank question alone. Most questions need no lead-in.
4. The lead-in only states the fact. Never say the company wants, plans or will do anything. The bank question that follows talks about "your company".
5. Facts under "Background only" help you choose questions and must never appear in a lead-in. Never add facts, numbers or names that are not in the cited fact.
6. Suggest minutes for each question. All questions share {minutes} minutes.{round_rule}

Reply with JSON only, in exactly this shape:
{{"questions": [{{"bank_id": "ps-08", "lead_in": "One sentence stating fact F2.", "fact_used": "F2", "relevance": "both are about voice features", "minutes": 5}}, {{"bank_id": "ps-01", "lead_in": "", "fact_used": "", "relevance": "", "minutes": 4}}]}}"""

ORDER_RULES = {
    "standard": "Order them like a real interview: an easier opener first, the hardest in the middle.",
    "tough": "This is a tough round: prefer the hardest questions in the bank, the ones with the most trade-offs "
             "and ambiguity, and start with a hard one. No easy warm-up.",
}
JD_EXCERPT_CHARS = 1500  # the bank planner sees only the start of the job post, to choose questions

WEAK_RULE = ("\n{n}. From past sessions the candidate is weak at: {tags}. At least {need} of your picks must "
             "carry one of these tags in [brackets].")

BEHAVIOURAL_RULE = ("\n7. This is a behavioural round: questions are about the candidate's own past, so never add "
                    "a lead-in. Only pick and order the questions, using the facts to choose what fits the role.")

EXPERIENCE_PROMPT = """You write the questions for a resume deep-dive interview round.

Rules:
1. Write {low} to {high} questions. Each one is about ONE item on the resume below. Put the id of the line it comes from (like "R7") in "resume_line".
2. Each question asks the candidate to walk through that item: the situation, their own part, the decisions and trade-offs, the result and what they learned. One question, at most {max_words} words, speaking to the candidate as "you".
3. Use only names, products, companies and numbers from the line you cite or the ## heading above it. Never bring in a detail from another line, and never invent or guess one. If the cited line gives no number, do not add one.
4. Cover different jobs or projects. Start with the items most relevant to the target role.
5. Suggest minutes for each question. All questions share {minutes} minutes.

Reply with JSON only, in exactly this shape:
{{"questions": [{{"resume_line": "R4", "question": "Walk me through ...", "minutes": 5}}]}}"""

SCREENING_PROMPT = """You write short resume probes for a recruiter screening call.

The call already asks four fixed questions: the candidate's background, why this company, why they want to move and what they want next. Do not repeat those.

Rules:
1. Write {low} to {high} probes. Each one checks ONE item on the resume below. Put the id of the line it comes from (like "R7") in "resume_line".
2. A probe is a quick, friendly question a recruiter would ask to understand that item, at most 30 words, speaking to the candidate as "you".
3. Use only names, products, companies and numbers from the line you cite or the ## heading above it. Never bring in a detail from another line, and never invent or guess one. If the cited line gives no number, do not add one.
4. Pick items most relevant to the target role, from different jobs or projects.

Reply with JSON only, in exactly this shape:
{{"questions": [{{"resume_line": "R4", "question": "Can you tell me more about ...?"}}]}}"""

RETRY_TEXT = ("Your last reply could not be used: {problems}. Reply again with JSON only, "
              "in exactly the shape described, following every rule.")


_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[A-Za-z][\w\-'’]*")
# A lead-in states a fact. It must not claim what the company intends to do.
_INTENT = re.compile(
    r"\b(wants?|wanted|wishes|plans? to|planning|planned|will|intends?|is going to|considering|"
    r"exploring|aims? to|hopes? to|looking to|set to)\b", re.IGNORECASE)
# Capitalised words that often start a question. They are not names.
_STARTERS = {
    "a", "an", "the", "you", "your", "i", "we", "what", "how", "why", "which", "who", "where", "when", "can",
    "could", "would", "did", "do", "does", "was", "were", "is", "are", "tell", "walk", "describe", "explain",
    "share", "talk", "take", "let", "looking", "thinking", "in", "at", "on", "for", "as", "after", "before",
    "during", "given", "if", "this", "that", "please", "since", "while", "once", "going", "back", "with",
    "from", "about", "across", "so", "and", "now", "regarding", "considering", "based", "earlier",
    "previously", "first", "also", "then", "but", "or", "because", "like", "following", "speaking",
    "moving", "turning", "still", "over", "between", "beyond", "outside", "besides", "apart", "overall",
    "imagine", "suppose", "say", "think", "picture", "help", "give", "name", "pick",
}
# Common words that do not show a question is about its cited line.
_PLAIN = {
    "about", "after", "also", "and", "because", "before", "being", "between", "could", "from", "have", "into",
    "more", "most", "only", "other", "over", "such", "than", "that", "their", "them", "then", "there", "these",
    "they", "this", "through", "under", "using", "very", "were", "what", "when", "where", "which", "while",
    "with", "would", "your", "walk", "tell", "team", "work", "worked", "role",
}

# Words too general to show that a fact and a question share a topic.
_GENERIC = _PLAIN | {
    "company", "companies", "business", "businesses", "product", "products", "user", "users", "customer",
    "customers", "manager", "managers", "people", "teams", "small", "large", "first", "time", "simple", "easy",
    "good", "better", "many", "every", "each", "help", "helps", "provide", "provides", "providing", "offer",
    "offers", "offering", "understand", "understands", "expected", "based", "leading", "make", "makes", "like",
    "some", "both", "just", "them", "will", "want", "wants",
}


def _numbers(text: str) -> set[str]:
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def _strip_possessive(word: str) -> str:
    return re.sub(r"['’]s?$", "", word)


def _names(text: str, *, first_words: bool = False) -> set[str]:
    """Capitalised words in the text.

    By default the first word of each sentence is skipped, since it is
    capitalised anyway. With first_words, it is checked too unless it is a
    common starter like "How" or "Tell".
    """
    out = set()
    for sentence in re.split(r"(?<=[.?!])\s+", text.strip()):
        for i, w in enumerate(_WORD.findall(sentence)):
            w = _strip_possessive(w)
            if len(w) < 2 or not any(c.isupper() for c in w):
                continue
            if i == 0 and (not first_words or w.lower() in _STARTERS):
                continue
            out.add(w)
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


def _words(text: str) -> set[str]:
    return {_strip_possessive(w) for w in _WORD.findall(text)}


def _known_name(name: str, known_text: str) -> bool:
    return any(_same_word(name, w) for w in _words(known_text))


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


def skill_tags(q: BankQuestion) -> list[str]:
    """The skills a bank question tests, as short tags."""
    return [TAGS[s] for s in question_skills(q.strong_answer)]


def _user_message(setup: SessionSetup, pool: list[BankQuestion], facts: _Facts,
                  memory: dict[str, Any] | None = None) -> str:
    # Question texts and skill tags only: the rubrics stay in the bank, which
    # keeps the prompt small now that each round has about 30 questions.
    bank = "\n".join(f"{q.id} [{', '.join(skill_tags(q))}]: {q.text}" for q in pool)
    past = f"\n\nFrom past sessions:\n{memory['text']}" if memory and memory.get("text") else ""
    if setup.has_jd:
        jd = " ".join(setup.job_description.split())[:JD_EXCERPT_CHARS]
        past += f"\n\nJob description (only to choose questions, never quote it):\n{jd}"
    return (
        f"Role: {setup.target_role} ({setup.seniority}) at {setup.company}\n"
        f"Round: {setup.round_type.label}, {setup.length_minutes} minutes\n\n"
        f"Question bank:\n{bank}\n\n{facts.prompt_block()}{past}"
    )


# --- memory rules: no repeats, and questions that work on weak skills ------------------


MIN_WEAK_PICKS = 2


def _targets(q: BankQuestion, weak: list[str]) -> list[str]:
    return [s for s in question_skills(q.strong_answer) if s in weak]


def _fresh_pool(pool: list[BankQuestion], memory: dict[str, Any] | None, target: int) -> tuple[list[BankQuestion], str | None]:
    """The pool without questions from the last few sessions, unless that leaves too few."""
    avoid = set((memory or {}).get("avoid_ids") or [])
    fresh = [q for q in pool if q.id not in avoid]
    if len(fresh) == len(pool):
        return pool, None
    if len(fresh) < target:
        return pool, "Too few new questions were left, so some from your last sessions may come back."
    return fresh, None


def _weak_need(pool: list[BankQuestion], weak: list[str], target: int) -> int:
    """How many picks must test a weak skill: 2, or fewer if the pool cannot give that many."""
    if not weak:
        return 0
    return min(MIN_WEAK_PICKS, target, sum(1 for q in pool if _targets(q, weak)))


_BULLET = re.compile(r"^[●•▪◦·*\-–]\s*")
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?"
_DATES = re.compile(rf"\b{_MONTH}\s*\d{{4}}\b|\b\d{{4}}\s*[–\-]\s*(?:\d{{4}}|now|present)\b", re.IGNORECASE)


class ResumeItem(BaseModel):
    text: str  # one bullet or paragraph, with its wrapped lines joined
    heading: str = ""  # the job heading above it, like "Product Manager | Streamly Pvt Ltd - Jan 2024 – Present"


class ResumeLines:
    """The resume split into items the model can cite, R1 to Rn.

    PDFs wrap one bullet over several lines, so wrapped lines are joined back
    into one item. Headings (job titles, company and date lines, section
    names) are shown to the model but are not citable. Each item remembers
    the heading above it, since a bullet rarely repeats the employer name.
    """

    PREFIX = "R"
    MAX_CHARS = MAX_RESUME_CHARS

    def __init__(self, text: str):
        raw = [re.sub(r"\s+", " ", l).strip() for l in text.splitlines()]
        raw = [l for l in raw if len(l) >= 3]
        self.items: dict[str, ResumeItem] = {}
        self._order: list[tuple[str, str]] = []  # ("heading", text) or ("item", id)
        heading: list[str] = []
        last_kind = None
        used = 0
        for i, line in enumerate(raw):
            if used + len(line) > self.MAX_CHARS:
                break
            used += len(line)
            next_line = raw[i + 1] if i + 1 < len(raw) else ""
            if _BULLET.match(line):
                kind, line = "bullet", _BULLET.sub("", line)
            elif self._is_heading(line, next_line):
                kind = "heading"
            elif last_kind in ("bullet", "text"):
                key = next(reversed(self.items))
                self.items[key].text += " " + line  # a wrapped line
                continue
            else:
                kind = "text"
            if kind == "heading":
                heading = heading + [line] if last_kind == "heading" else [line]
                self._order.append(("heading", line))
            else:
                key = f"{self.PREFIX}{len(self.items) + 1}"
                self.items[key] = ResumeItem(text=line, heading=" | ".join(heading))
                self._order.append(("item", key))
            last_kind = kind

    @staticmethod
    def _is_heading(line: str, next_line: str) -> bool:
        letters = [c for c in line if c.isalpha()]
        all_caps = len(letters) >= 3 and all(c.isupper() for c in letters)
        return all_caps or bool(_DATES.search(line)) or (bool(_DATES.search(next_line)) and not _BULLET.match(next_line))

    def __contains__(self, key: str) -> bool:
        return key in self.items

    def __getitem__(self, key: str) -> ResumeItem:
        return self.items[key]

    def __len__(self) -> int:
        return len(self.items)

    def cited(self, key: str) -> str:
        return f"{key}: {self.items[key].text}"

    def prompt_text(self) -> str:
        return "\n".join(f"## {v}" if kind == "heading" else f"{v}: {self.items[v].text}" for kind, v in self._order)


def resume_lines(text: str) -> ResumeLines:
    return ResumeLines(text)


def _resume_message(setup: SessionSetup, lines: ResumeLines) -> str:
    return (f"Target role: {setup.target_role} ({setup.seniority}) at {setup.company}\n\n"
            f"Resume (lines starting with ## are headings and cannot be cited):\n{lines.prompt_text()}")


# --- checking the model's reply ------------------------------------------------------


def _problems(draft: _Draft, pool: dict[str, BankQuestion], length: int, round_type: RoundType,
              weak: list[str] | None = None, need: int = 0) -> list[str]:
    """Reasons the whole reply is unusable. Empty means it can be used."""
    problems = []
    # An exact count, not a range: given a range the model picks the fewest.
    target = default_count(length, round_type)
    if len(draft.questions) != target:
        problems.append(f"it had {len(draft.questions)} questions, it must have exactly {target}")
    ids = [q.bank_id for q in draft.questions]
    unknown = [i for i in ids if i not in pool]
    if unknown:
        problems.append(f"these ids are not in the bank list: {', '.join(unknown)}")
    if len(set(ids)) != len(ids):
        problems.append("it used the same bank id twice")
    if need and not unknown:
        hits = sum(1 for i in ids if _targets(pool[i], weak or []))
        if hits < need:
            tags = ", ".join(TAGS[w] for w in weak or [])
            problems.append(f"only {hits} picks carry a weak skill tag ({tags}); at least {need} must")
    return problems


def _topic_words(text: str, skip: set[str]) -> set[str]:
    return {w.lower() for w in _words(text) if len(w) >= 4 and w.lower() not in _GENERIC and w.lower() not in skip}


def _shares_topic(lead: str, fact: str, question: BankQuestion, setup: SessionSetup) -> bool:
    """True when the lead-in or its fact shares a real topic word with the question or its rubric.

    A backstop for the model's own "relevance" note. The company name, the
    role and very general words do not count, so "Razorpay is a fintech
    company" before a marketplace search question shares nothing.
    """
    skip = {w.lower() for w in _words(" ".join([setup.company, setup.target_role, setup.seniority]))}
    said = _topic_words(f"{lead} {fact}", skip)
    asked = _topic_words(" ".join([question.text, *question.strong_answer]), skip)
    return any(_same_word(a, b) for a in said for b in asked)


def _lead_in_problem(q: _DraftQuestion, facts: _Facts, setup: SessionSetup,
                     question: BankQuestion | None = None) -> str | None:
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
    if not (q.relevance or "").strip():
        return f"the lead-in for {q.bank_id} did not say how its fact relates to the question"
    if question is not None and not _shares_topic(lead, fact, question, setup):
        return f"the lead-in for {q.bank_id} states a fact unrelated to the question's topic"
    return None


def _known_text(setup: SessionSetup) -> str:
    """What any resume question may mention: the target company, role and seniority."""
    return " ".join([setup.company, setup.target_role, setup.seniority])


def _resume_problem(q, lines: ResumeLines, known: str, max_words: int, *, cite: str | None = None,
                    what: str = "resume line") -> str | None:
    """Why a question written from the resume breaks a rule, or None if it can stay.

    Numbers and names must come from the cited item itself or the job
    heading above it (title, company, dates), or the target company and role.
    Something true elsewhere in the resume is not enough: it would tie two
    unrelated pieces of work together.
    """
    cite = q.resume_line if cite is None else cite
    if cite not in lines:
        return f"it cited {cite or 'no line'}, which is not a {what}"
    if len(q.question.split()) > max_words:
        return "it was too long"
    item = lines[cite]
    allowed = " ".join([item.text, item.heading, known])
    where = f"its cited line {cite}"
    extra = _numbers(q.question) - _numbers(allowed)
    if extra:
        return f"it used a number not in {where} ({', '.join(sorted(extra))})"
    unknown = sorted(n for n in _names(q.question, first_words=True) if not _known_name(n, allowed))
    if unknown:
        return f"it used a name not in {where} ({', '.join(unknown)})"
    line_words = {w for w in _words(item.text) if len(w) >= 4 and w.lower() not in _PLAIN}
    if line_words and not any(_same_word(w, x) for w in _words(q.question) for x in line_words):
        return f"it does not mention anything from its cited line {cite}"
    return None


def _build_plan(setup: SessionSetup, draft: _Draft, pool: dict[str, BankQuestion], facts: _Facts,
                made_by: str, company_note: str | None, weak: list[str] | None = None) -> RoundPlan:
    notes = []
    minutes = fit_minutes([q.minutes for q in draft.questions], question_minutes(setup.length_minutes),
                          min_minutes(setup.round_type))
    questions = []
    for i, (q, mins) in enumerate(zip(draft.questions, minutes), 1):
        original = pool[q.bank_id]
        lead, fact_used = (q.lead_in or "").strip() or None, None
        if lead and setup.round_type == RoundType.BEHAVIOURAL:
            # Behavioural questions ask about the candidate's own past. Company
            # context would make them about a job the candidate never had.
            lead = None
        if lead:
            problem = _lead_in_problem(q, facts, setup, original)
            if problem:
                notes.append(f"Question {i}: {problem}, so it has no lead-in.")
                lead = None
            else:
                f = facts.usable[q.fact_used[0]]
                fact_used = f"{f.text} [{f.source_label}]"
        if lead and lead[-1] not in ".?!":
            lead += "."
        item = _bank_item(original, i, mins)
        item.lead_in, item.fact_used = lead, fact_used
        item.targets = _targets(original, weak or [])
        item.text = f"{lead} {original.text}" if lead else original.text
        questions.append(item)
    return _new_plan(setup, questions, made_by, notes, company_note)


class _ResumeQuestions:
    """Turns a model reply into checked resume questions, swapping bad ones for bank questions."""

    def __init__(self, setup: SessionSetup, role: RoleBank, lines: ResumeLines, max_words: int):
        self.setup, self.role, self.lines, self.max_words = setup, role, lines, max_words
        self.known = _known_text(setup)
        spare = role.for_round(RoundType.BEHAVIOURAL)
        random.Random(setup.session_id).shuffle(spare)
        self.spare_order = spare  # same order for the same session

    def build(self, draft: _ResumeDraft, label: str) -> tuple[list[tuple[PlannedQuestion, float | None]], list[str]]:
        """Checked questions (minutes still to fit) plus notes on anything replaced."""
        out, notes, seen = [], [], set()
        self.spare = list(self.spare_order)
        for i, q in enumerate(draft.questions, 1):
            problem = _resume_problem(q, self.lines, self.known, self.max_words)
            if problem is None and q.question.strip().lower() in seen:
                problem = "it repeated another question"
            if problem:
                spare = self.spare.pop(0)
                notes.append(f"{label} {i}: {problem}, so it was replaced with {spare.id} from the behavioural bank.")
                out.append((_bank_item(spare, 0, 0), q.minutes))
                continue
            seen.add(q.question.strip().lower())
            rubric = self.role.resume_question
            out.append((PlannedQuestion(
                position=0, bank_id=f"rq-{i:02d}", kind="resume", bank_text=q.question.strip(),
                text=q.question.strip(), minutes=0, rubric=list(rubric.strong_answer),
                follow_ups=list(rubric.follow_ups), resume_line=self.lines.cited(q.resume_line),
            ), q.minutes))
        return out, notes


def _finish(setup: SessionSetup, items: list[tuple[PlannedQuestion, float | None]], made_by: str,
            notes: list[str], fallback: bool = False) -> RoundPlan:
    """Number the questions, share out the minutes and build the plan."""
    minutes = fit_minutes([w for _, w in items], question_minutes(setup.length_minutes),
                          min_minutes(setup.round_type))
    questions = []
    for i, ((q, _), mins) in enumerate(zip(items, minutes), 1):
        q.position, q.minutes = i, mins
        questions.append(q)
    return _new_plan(setup, questions, made_by, notes, fallback=fallback)


# --- fallbacks -------------------------------------------------------------------------


def _openers_only(setup: SessionSetup, role: RoleBank, made_by: str, notes: list[str],
                  fallback: bool = False) -> RoundPlan:
    openers = role.for_round(RoundType.SCREENING)[:4]
    items = [(_bank_item(q, 0, 0, kind="opener"), 1.5 if n == 0 else 1.0) for n, q in enumerate(openers)]
    return _finish(setup, items, made_by, notes, fallback)


def fallback_plan(setup: SessionSetup, bank: QuestionBank, reason: str,
                  company_note: str | None = None, memory: dict[str, Any] | None = None) -> RoundPlan:
    """Pick questions straight from the bank, with equal time each.

    The pick is random but repeatable: the same session always gets the same
    questions, which makes a resumed session and the tests predictable.
    Experience falls back to behavioural questions, screening to the openers.
    For a bank round with memory, questions from the last sessions are left
    out and the first picks are ones that work on a weak skill.
    """
    role = bank.role(setup.role_id)
    note = f"The model could not plan the round ({reason}), so questions come straight from the bank."
    if setup.round_type == RoundType.SCREENING:
        return _openers_only(setup, role, "question bank (fallback)", [note], fallback=True)
    source = RoundType.BEHAVIOURAL if setup.round_type == RoundType.EXPERIENCE else setup.round_type
    pool = role.for_round(source)
    n = min(default_count(setup.length_minutes, setup.round_type), len(pool))
    if setup.round_type == RoundType.EXPERIENCE:
        picked = random.Random(setup.session_id).sample(pool, n)
        return _finish(setup, [(_bank_item(q, 0, 0), None) for q in picked], "question bank (fallback)",
                       [note.replace("from the bank", "from the behavioural bank")], fallback=True)
    pool, pool_note = _fresh_pool(pool, memory, n)
    weak = (memory or {}).get("weak_skills") or []
    rng = random.Random(setup.session_id)
    hitting = [q for q in pool if _targets(q, weak)]
    first = rng.sample(hitting, _weak_need(pool, weak, n))
    picked = first + rng.sample([q for q in pool if q not in first], n - len(first))
    draft = _Draft(questions=[_DraftQuestion(bank_id=q.id) for q in picked])
    plan = _build_plan(setup, draft, {q.id: q for q in pool}, _Facts([]), "question bank (fallback)", company_note,
                       weak)
    if pool_note:
        plan.notes.append(pool_note)
    plan.fallback = True
    plan.notes.append(note)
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


def _ask(chat_factory, base: list, build: Callable[[Any, str], tuple[Any, list[str]]]) -> tuple[Any, list[str]]:
    """Ask the model, with one retry. Returns (result or None, reasons it failed)."""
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
            problems = ["it was cut off by the length limit; keep it short"]
        else:
            try:
                data = _extract_json(_reply_text(reply))
            except ValueError:
                data, problems = None, ["it was not valid JSON in the required shape"]
            if data is not None:
                result, problems = build(data, who)
                if not problems:
                    return result, reasons
        reasons.append(f"{who}: {'; '.join(problems)}")
        log.warning("plan attempt %d: %s: %s", attempt + 1, who, "; ".join(problems))
        messages = base + [HumanMessage(RETRY_TEXT.format(problems="; ".join(problems)))]
    return None, reasons


def _errors(exc: ValidationError) -> list[str]:
    return [e["msg"] for e in exc.errors()]


def _plan_bank_round(setup, bank, role, brief, chat_factory, memory=None) -> RoundPlan:
    facts_list, company_note = _company_facts(brief)
    facts = _Facts(facts_list)
    target = default_count(setup.length_minutes, setup.round_type)
    pool_list, pool_note = _fresh_pool(role.for_round(setup.round_type), memory, target)
    pool = {q.id: q for q in pool_list}
    weak = (memory or {}).get("weak_skills") or []
    need = _weak_need(pool_list, weak, target)

    round_rule = BEHAVIOURAL_RULE if setup.round_type == RoundType.BEHAVIOURAL else ""
    if need:
        round_rule += WEAK_RULE.format(n=8 if round_rule else 7, tags=", ".join(TAGS[w] for w in weak), need=need)
    system = SYSTEM_PROMPT.format(target=target, max_words=MAX_LEAD_IN_WORDS,
                                  minutes=question_minutes(setup.length_minutes), round_rule=round_rule,
                                  order_rule=ORDER_RULES[setup.difficulty],
                                  jd_hint=" and the job description" if setup.has_jd else "")
    base = [SystemMessage(system), HumanMessage(_user_message(setup, pool_list, facts, memory))]
    token_log.info("plan prompt ~%d tokens, %d bank questions, %d usable and %d background facts",
                   _estimate(system + base[1].content), len(pool_list), len(facts.usable), len(facts.background))

    def build(data, who):
        try:
            draft = _Draft.model_validate(data)
        except ValidationError:
            return None, ["it was not valid JSON in the required shape"]
        problems = _problems(draft, pool, setup.length_minutes, setup.round_type, weak, need)
        if problems:
            return None, problems
        try:
            return _build_plan(setup, draft, pool, facts, who, company_note, weak), []
        except ValidationError as exc:
            return None, _errors(exc)

    plan, reasons = _ask(chat_factory, base, build)
    if plan is None:
        return fallback_plan(setup, bank, "; ".join(reasons) or "no reply", company_note, memory)
    if pool_note:
        plan.notes.append(pool_note)
    return plan


def _plan_experience(setup, bank, role, chat_factory) -> RoundPlan:
    lines = resume_lines(setup.resume_text)
    low, high = count_range(setup.length_minutes, RoundType.EXPERIENCE)
    system = EXPERIENCE_PROMPT.format(low=low, high=high, max_words=MAX_RESUME_QUESTION_WORDS,
                                      minutes=question_minutes(setup.length_minutes))
    base = [SystemMessage(system), HumanMessage(_resume_message(setup, lines))]
    token_log.info("experience prompt ~%d tokens, %d resume items", _estimate(system + base[1].content), len(lines))
    checker = _ResumeQuestions(setup, role, lines, MAX_RESUME_QUESTION_WORDS)

    def build(data, who):
        try:
            draft = _ResumeDraft.model_validate(data)
        except ValidationError:
            return None, ["it was not valid JSON in the required shape"]
        if not low <= len(draft.questions) <= high:
            return None, [f"it had {len(draft.questions)} questions, it must have {low} to {high}"]
        items, notes = checker.build(draft, "Question")
        try:
            return _finish(setup, items, who, notes), []
        except ValidationError as exc:
            return None, _errors(exc)

    plan, reasons = _ask(chat_factory, base, build)
    return plan or fallback_plan(setup, bank, "; ".join(reasons) or "no reply")


def _plan_screening(setup, bank, role, chat_factory) -> RoundPlan:
    p_low, p_high = probe_range(setup.length_minutes)
    if not setup.has_resume:
        return _openers_only(setup, role, "question bank",
                             ["No resume was given, so the screening round uses the four openers only."])
    if p_high <= 0:
        return _openers_only(setup, role, "question bank",
                             ["The session is too short for resume probes, so it uses the four openers only."])
    lines = resume_lines(setup.resume_text)
    system = SCREENING_PROMPT.format(low=p_low, high=p_high)
    base = [SystemMessage(system), HumanMessage(_resume_message(setup, lines))]
    token_log.info("screening prompt ~%d tokens, %d resume items", _estimate(system + base[1].content), len(lines))
    checker = _ResumeQuestions(setup, role, lines, 30)
    openers = role.for_round(RoundType.SCREENING)[:4]

    def build(data, who):
        try:
            draft = _ResumeDraft.model_validate(data)
        except ValidationError:
            return None, ["it was not valid JSON in the required shape"]
        if not p_low <= len(draft.questions) <= p_high:
            return None, [f"it had {len(draft.questions)} probes, it must have {p_low} to {p_high}"]
        probes, notes = checker.build(draft, "Probe")
        # Background first, then the probes while the background is fresh,
        # then the other openers in order.
        items = [(_bank_item(openers[0], 0, 0, kind="opener"), 1.5)]
        items += [(q, 1.0) for q, _ in probes]
        items += [(_bank_item(o, 0, 0, kind="opener"), 1.0) for o in openers[1:]]
        try:
            return _finish(setup, items, who, notes), []
        except ValidationError as exc:
            return None, _errors(exc)

    plan, reasons = _ask(chat_factory, base, build)
    return plan or fallback_plan(setup, bank, "; ".join(reasons) or "no reply")


@traceable(name="plan_round")
def plan_round(setup: SessionSetup, brief: CompanyBrief | None, *, chat_factory=None,
               bank: QuestionBank | None = None, memory: dict[str, Any] | None = None) -> RoundPlan:
    """Plan one round. memory (from app.memory) is used by bank rounds only:
    experience and screening rounds are built from the resume and openers."""
    bank = bank or default_bank()
    chat_factory = chat_factory or _default_chat_factory
    role = bank.role(setup.role_id)
    if setup.round_type == RoundType.EXPERIENCE:
        if not setup.has_resume:
            raise ResumeRequiredError(RESUME_REQUIRED)
        plan = _plan_experience(setup, bank, role, chat_factory)
    elif setup.round_type == RoundType.SCREENING:
        return _plan_screening(setup, bank, role, chat_factory)
    else:
        plan = _plan_bank_round(setup, bank, role, brief, chat_factory, memory)
    from app.planning.jd import add_jd_questions  # here: jd.py builds on this module

    return add_jd_questions(plan, setup, chat_factory)


def planner_node(state: dict[str, Any], *, chat_factory=None, bank: QuestionBank | None = None) -> dict[str, Any]:
    """LangGraph node: reads setup and brief from the state, adds the plan.

    The interview graph keeps its state as plain JSON, so setup and brief
    may arrive as dicts. The plan goes back as a dict for the same reason.
    """
    setup = state["setup"]
    if isinstance(setup, dict):
        setup = SessionSetup.model_validate(setup)
    brief = state.get("brief")
    if isinstance(brief, dict):
        brief = CompanyBrief.model_validate(brief)
    plan = plan_round(setup, brief, chat_factory=chat_factory, bank=bank, memory=state.get("memory"))
    return {"plan": plan.model_dump(mode="json")}


# --- printing ---------------------------------------------------------------------------


def format_plan(plan: RoundPlan) -> str:
    q_minutes = plan.total_minutes - plan.reserve_minutes
    with_lead = sum(1 for q in plan.questions if q.has_lead_in)
    from_resume = sum(1 for q in plan.questions if q.kind == "resume")
    extra = f"{with_lead} with a company lead-in"
    if plan.round_type in (RoundType.EXPERIENCE, RoundType.SCREENING):
        extra = f"{from_resume} written from the resume"
    lines = [
        f"Round plan: {plan.round_type.label}, {plan.length_minutes} minutes "
        f"({plan.role}, {plan.seniority} at {plan.company})",
        f"Made by {plan.made_by}. {len(plan.questions)} questions ({extra}), "
        f"{q_minutes} minutes of questions plus {plan.reserve_minutes} for the intro and wrap-up.",
    ]
    if plan.company_note:
        lines += ["", plan.company_note, "The round uses general questions for the role."]
    for q in plan.questions:
        tag = {"bank": q.bank_id, "opener": f"{q.bank_id}, opener", "resume": f"{q.bank_id}, from the resume",
               "jd": f"{q.bank_id}, from the job description"}[q.kind]
        lines += ["", f"{q.position}. [{q.minutes} min] ({tag}) {q.text}"]
        if q.lead_in:
            lines.append(f"   Lead-in fact: {q.fact_used}")
        if q.resume_line:
            lines.append(f"   Resume line {q.resume_line}")
        if q.jd_line:
            lines.append(f"   Job description line {q.jd_line}")
        if q.targets:
            lines.append("   >> Works on your weak skill: " + ", ".join(TAGS[t] for t in q.targets))
        lines.append("   Strong answer covers:")
        lines += [f"     - {p}" for p in q.rubric]
        lines.append("   Example follow-ups: " + " | ".join(q.follow_ups))
    if plan.notes:
        lines += ["", "Notes:"] + [f"  - {n}" for n in plan.notes]
    return "\n".join(lines)
