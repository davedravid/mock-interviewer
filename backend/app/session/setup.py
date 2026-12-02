"""What we know about a session before the interview starts.

SessionSetup is the form the candidate fills in: who they are, which job, which
company, what kind of round and how long. The resume is optional. Without one
the interview still runs, only the story features (Phase 2) are off.

The candidate name and resume live in their own fields on purpose. The grader
(Phase 3) must never see them, so they are never mixed into the transcript.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field, field_validator

RESUME_FILE_SUFFIXES = (".pdf", ".txt", ".md")


class RoundType(str, Enum):
    PRODUCT_SENSE = "product_sense"
    METRICS_ANALYTICS = "metrics_analytics"
    BEHAVIOURAL = "behavioural"
    STRATEGY = "strategy"
    EXECUTION = "execution"

    @property
    def label(self) -> str:
        return {
            "product_sense": "Product sense",
            "metrics_analytics": "Metrics / analytics",
            "behavioural": "Behavioural",
            "strategy": "Strategy",
            "execution": "Execution",
        }[self.value]


_ROUND_ALIASES = {
    "product_sense": RoundType.PRODUCT_SENSE,
    "product": RoundType.PRODUCT_SENSE,
    "metrics_analytics": RoundType.METRICS_ANALYTICS,
    "metrics": RoundType.METRICS_ANALYTICS,
    "analytics": RoundType.METRICS_ANALYTICS,
    "behavioural": RoundType.BEHAVIOURAL,
    "behavioral": RoundType.BEHAVIOURAL,
    "strategy": RoundType.STRATEGY,
    "execution": RoundType.EXECUTION,
}


def parse_round_type(value: str | RoundType) -> RoundType:
    """Accepts 'metrics/analytics', 'Product sense', 'behavioral' and similar."""
    if isinstance(value, RoundType):
        return value
    key = re.sub(r"[\s/\-]+", "_", value.strip().lower())
    if key in _ROUND_ALIASES:
        return _ROUND_ALIASES[key]
    allowed = ", ".join(r.value for r in RoundType)
    raise ValueError(f"Unknown round type '{value}'. Use one of: {allowed}")


class ResumeResult(BaseModel):
    text: str | None
    source: str  # "pasted text", a file path or "none"
    warning: str | None = None


def load_resume(value: str | None) -> ResumeResult:
    """Turn the resume input into plain text.

    A value ending in .pdf, .txt or .md is treated as a file path. Anything
    else is treated as the resume text itself. Problems never stop the
    session: they return no text plus a warning the CLI shows.
    """
    if value is None or not value.strip():
        return ResumeResult(text=None, source="none", warning="No resume given. Story features will be off.")

    raw = value.strip().strip('"')
    if raw.lower().endswith(RESUME_FILE_SUFFIXES):
        path = Path(raw).expanduser()
        if not path.is_file():
            return ResumeResult(text=None, source=str(path), warning=f"Resume file not found: {path}")
        try:
            if path.suffix.lower() == ".pdf":
                text = _read_pdf(path)
            else:
                text = path.read_text(encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            return ResumeResult(text=None, source=str(path), warning=f"Could not read the resume file: {exc}")
        text = text.strip()
        if not text:
            return ResumeResult(
                text=None,
                source=str(path),
                warning="The resume file has no readable text (a scanned PDF?). Story features will be off.",
            )
        return ResumeResult(text=text, source=str(path))

    return ResumeResult(text=raw, source="pasted text")


def _read_pdf(path: Path) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    return "\n".join((page.extract_text() or "") for page in reader.pages)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class SessionSetup(BaseModel):
    session_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    created_at: datetime = Field(default_factory=_utc_now)

    candidate_name: str = Field(min_length=1)
    resume_text: str | None = None
    resume_source: str = "none"
    resume_warning: str | None = None

    target_role: str = Field(min_length=1)
    company: str = Field(min_length=1)
    round_type: RoundType
    seniority: str = Field(min_length=1)
    length_minutes: int = Field(default=30, ge=10, le=90)

    @field_validator("candidate_name", "target_role", "company", "seniority", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("round_type", mode="before")
    @classmethod
    def _round(cls, v):
        return parse_round_type(v)

    @property
    def has_resume(self) -> bool:
        return bool(self.resume_text)

    @classmethod
    def from_inputs(cls, *, resume: str | None = None, **fields) -> "SessionSetup":
        """Build a setup from raw inputs, loading the resume from text or a file."""
        result = load_resume(resume)
        return cls(
            resume_text=result.text,
            resume_source=result.source,
            resume_warning=result.warning,
            **fields,
        )
