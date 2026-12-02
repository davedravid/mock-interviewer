"""The question bank: original interview questions, loaded and checked.

The questions live in question_bank.json next to this file. Loading checks
every question with Pydantic, so a typo in the JSON fails loudly at start-up
instead of quietly producing a broken interview.
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, Field, field_validator, model_validator

from app.session.setup import RoundType

BANK_FILE = Path(__file__).with_name("question_bank.json")


class BankQuestion(BaseModel):
    id: str = Field(pattern=r"^[a-z]{2}-\d{2}$")
    round_type: RoundType
    text: str = Field(min_length=10)
    strong_answer: list[str] = Field(min_length=3, max_length=5)  # what a strong answer covers
    follow_ups: list[str] = Field(min_length=2, max_length=3)

    @field_validator("strong_answer", "follow_ups")
    @classmethod
    def _no_blanks(cls, items: list[str]) -> list[str]:
        if any(not i.strip() for i in items):
            raise ValueError("empty item")
        return items


class QuestionBank(BaseModel):
    version: int
    note: str = ""
    questions: list[BankQuestion]

    @model_validator(mode="after")
    def _unique(self) -> "QuestionBank":
        ids = [q.id for q in self.questions]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise ValueError(f"duplicate question ids: {sorted(dupes)}")
        texts = [q.text.strip().lower() for q in self.questions]
        if len(set(texts)) != len(texts):
            raise ValueError("two questions have the same text")
        return self

    def for_round(self, round_type: RoundType) -> list[BankQuestion]:
        return [q for q in self.questions if q.round_type == round_type]

    def get(self, question_id: str) -> BankQuestion | None:
        return next((q for q in self.questions if q.id == question_id), None)


def load_bank(path: Path = BANK_FILE) -> QuestionBank:
    return QuestionBank.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))


@lru_cache(maxsize=1)
def default_bank() -> QuestionBank:
    return load_bank()
