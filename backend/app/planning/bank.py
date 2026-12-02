"""The question bank: original interview questions, grouped by role.

Layout on disk:

    bank/
      product_manager/
        role.json            label, job titles, screening openers, resume rubric
        product_sense.json   {"questions": [...]}
        metrics_analytics.json
        ...

Each subfolder of bank/ is one role. Adding a new role (say a designer) means
adding a new folder with the same files. No code changes.

Loading checks every question with Pydantic, so a typo in the JSON fails
loudly at start-up instead of quietly producing a broken interview.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator, model_validator

from app.session.setup import RoundType

BANK_DIR = Path(__file__).with_name("bank")
DEFAULT_ROLE = "product_manager"

# Round types that come from bank files. Experience and screening are built
# from the resume and the screening openers instead.
BANK_ROUNDS = (
    RoundType.PRODUCT_SENSE,
    RoundType.METRICS_ANALYTICS,
    RoundType.BEHAVIOURAL,
    RoundType.STRATEGY,
    RoundType.EXECUTION,
)
PREFIXES = {
    RoundType.PRODUCT_SENSE: "ps",
    RoundType.METRICS_ANALYTICS: "ma",
    RoundType.BEHAVIOURAL: "bh",
    RoundType.STRATEGY: "st",
    RoundType.EXECUTION: "ex",
}
OPENER_PREFIX = "sc"


def _no_blanks(items: list[str]) -> list[str]:
    if any(not i.strip() for i in items):
        raise ValueError("empty item")
    return items


class BankQuestion(BaseModel):
    id: str = Field(pattern=r"^[a-z]{2}-\d{2}$")
    round_type: RoundType
    text: str = Field(min_length=10)
    strong_answer: list[str] = Field(min_length=3, max_length=5)  # what a strong answer covers
    follow_ups: list[str] = Field(min_length=2, max_length=3)

    @field_validator("strong_answer", "follow_ups")
    @classmethod
    def _blanks(cls, items: list[str]) -> list[str]:
        return _no_blanks(items)


class ResumeRubric(BaseModel):
    """The fixed rubric every resume question uses."""

    strong_answer: list[str] = Field(min_length=3, max_length=5)
    follow_ups: list[str] = Field(min_length=2, max_length=3)


class RoleBank(BaseModel):
    role: str = Field(pattern=r"^[a-z_]+$")
    label: str
    version: int = 1
    note: str = ""
    titles: list[str] = Field(min_length=1)
    rounds: dict[RoundType, list[BankQuestion]]
    screening_openers: list[BankQuestion] = Field(min_length=1)
    resume_question: ResumeRubric

    @model_validator(mode="after")
    def _check(self) -> "RoleBank":
        everything = [q for qs in self.rounds.values() for q in qs] + self.screening_openers
        ids = [q.id for q in everything]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate question ids: {sorted(dupes)}")
        texts = [q.text.strip().lower() for q in everything]
        if len(set(texts)) != len(texts):
            raise ValueError("two questions have the same text")
        for rt, qs in self.rounds.items():
            for q in qs:
                if q.round_type != rt or q.id[:2] != PREFIXES.get(rt):
                    raise ValueError(f"{q.id} is in the {rt.value} file but has the wrong prefix")
        for q in self.screening_openers:
            if q.id[:2] != OPENER_PREFIX or q.round_type != RoundType.SCREENING:
                raise ValueError(f"screening opener {q.id} must use the sc- prefix")
        return self

    @property
    def questions(self) -> list[BankQuestion]:
        return [q for qs in self.rounds.values() for q in qs]

    def for_round(self, round_type: RoundType) -> list[BankQuestion]:
        if round_type == RoundType.SCREENING:
            return list(self.screening_openers)
        return list(self.rounds.get(round_type, []))

    def get(self, question_id: str) -> BankQuestion | None:
        return next((q for q in self.questions + self.screening_openers if q.id == question_id), None)


class QuestionBank(BaseModel):
    roles: dict[str, RoleBank]

    @model_validator(mode="after")
    def _has_default(self) -> "QuestionBank":
        if DEFAULT_ROLE not in self.roles:
            raise ValueError(f"the bank needs a '{DEFAULT_ROLE}' role")
        return self

    def role(self, role_id: str) -> RoleBank:
        return self.roles.get(role_id) or self.roles[DEFAULT_ROLE]

    def match_role(self, target_role: str) -> tuple[str, str | None]:
        """Map free text like 'Senior PM, Payments' to a role id.

        The longest job title found as whole words wins. An unknown role uses
        product_manager, with a note saying so.
        """
        text = " " + re.sub(r"[^a-z0-9]+", " ", target_role.lower()).strip() + " "
        best: tuple[int, str] | None = None
        for role_id, rb in self.roles.items():
            for title in rb.titles:
                t = " " + re.sub(r"[^a-z0-9]+", " ", title.lower()).strip() + " "
                if t.strip() and t in text and (best is None or len(t) > best[0]):
                    best = (len(t), role_id)
        if best:
            return best[1], None
        label = self.roles[DEFAULT_ROLE].label
        return DEFAULT_ROLE, f"No question set for '{target_role}' yet, so this uses the {label} questions."


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def load_role(folder: Path) -> RoleBank:
    folder = Path(folder)
    meta = _read(folder / "role.json")
    rounds = {}
    for rt in BANK_ROUNDS:
        file = folder / f"{rt.value}.json"
        if file.is_file():
            rounds[rt] = [{**q, "round_type": rt.value} for q in _read(file)["questions"]]
    openers = [{**q, "round_type": RoundType.SCREENING.value} for q in meta.get("screening_openers", [])]
    return RoleBank.model_validate({**meta, "rounds": rounds, "screening_openers": openers})


def load_bank(folder: Path = BANK_DIR) -> QuestionBank:
    folder = Path(folder)
    roles = {}
    for sub in sorted(p for p in folder.iterdir() if p.is_dir() and (p / "role.json").is_file()):
        rb = load_role(sub)
        roles[rb.role] = rb
    return QuestionBank(roles=roles)


@lru_cache(maxsize=1)
def default_bank() -> QuestionBank:
    return load_bank()
