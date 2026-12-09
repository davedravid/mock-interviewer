"""Speech to text for the voice page: Whisper first, the browser's own text as the fallback.

Whisper is far better at Indian English and at names than the browser, but it
has one known failure: given near-silent audio it can invent text, like
"Thank you for watching". So:

1. A recording that is basically silent (under MIN_VOICED_MS of sound, as the
   page measured it) never goes to Whisper.
2. The page trims long silences before sending (static/audio.js).
3. Whisper's text is checked here. If it looks invented, or shares almost no
   words with what the browser heard live, the browser's text is used instead
   and the reason is logged and shown on the page.

A short word list (company, role, a few names from the resume and common PM
terms) goes to Whisper as its prompt, so it spells them right. Whisper reads
only about 224 tokens of prompt, so the list stays under MAX_PROMPT_WORDS.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable

from app.models import TranscribeError, transcribe

log = logging.getLogger("mock_interviewer.stt")

MIN_VOICED_MS = 400          # less sound than this: no Whisper call at all
MAX_WORDS_PER_SECOND = 5.0   # people speak about 2 to 3 words a second; more than 5 is invented
MIN_OVERLAP = 0.2            # share of the browser's words Whisper must also have
MIN_BROWSER_WORDS = 5        # below this the browser's text is too thin to compare with
MAX_PROMPT_WORDS = 60
RESUME_NAMES = 8

PM_TERMS = ["A/B testing", "PRD", "OKRs", "KPIs", "GTM", "MVP", "churn", "retention", "roadmap", "stakeholders",
            "user interviews", "competitors", "SQL", "API"]

# What Whisper says over silence or noise: words from video subtitles it was trained on.
_INVENTED = re.compile(
    r"thank(s| you) for watching|please subscribe|like and subscribe|subtitles? by|subtitled by|"
    r"transcri(bed|ption) by|amara\.org|see you (in the )?next (time|video)|don'?t forget to subscribe|"
    r"\bmbc\b|[♪♫]", re.IGNORECASE)

# Fallback reasons, as the page shows them.
REASONS = {
    "silence": "the recording was almost silent",
    "limit": "the Whisper limit was reached",
    "error": "Whisper failed",
    "invented": "Whisper's text looked invented",
    "mismatch": "Whisper's text did not match what you said",
}


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def vocabulary(setup: dict[str, Any] | None) -> str:
    """The short word list for Whisper's prompt: company, role, names from the resume, PM terms."""
    setup = setup or {}
    out: list[str] = []

    def add(term: str | None) -> None:
        term = (term or "").strip()
        if term and term.lower() not in {t.lower() for t in out}:
            out.append(term)

    add(setup.get("company"))
    add(setup.get("target_role"))
    # Capitalised words that recur in the resume: employers, products, tools.
    resume = setup.get("resume_text") or ""
    common = {"I", "The", "A", "An", "And", "In", "On", "At", "For", "With", "To", "Of", "My", "We", "Led", "Built",
              "Managed", "Worked", "Product", "Manager", "Senior", "Lead", "Experience", "Education", "Skills",
              "Projects", "Summary", "Present", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
              "Nov", "Dec", "India", "Bangalore", "Bengaluru", "Remote"}
    names = Counter(w for w in re.findall(r"\b[A-Z][A-Za-z0-9+.]{2,}\b", resume) if w not in common)
    for name, n in names.most_common(RESUME_NAMES * 2):
        if n >= 2 and len([t for t in out if t not in PM_TERMS]) < RESUME_NAMES + 2:
            add(name)
    for term in PM_TERMS:
        add(term)
    words, kept = 0, []
    for term in out:
        words += len(term.split())
        if words > MAX_PROMPT_WORDS:
            break
        kept.append(term)
    return ", ".join(kept) + "." if kept else ""


def suspect(text: str, browser_text: str, voiced_ms: float | None) -> str | None:
    """Why Whisper's text should not be trusted, as a REASONS key, or None when it looks fine."""
    words = _words(text)
    if not words:
        return None
    if _INVENTED.search(text):
        return "invented"
    if voiced_ms and voiced_ms > 0 and len(words) / max(voiced_ms / 1000, 0.5) > MAX_WORDS_PER_SECOND:
        return "invented"
    # The same three words over and over: a known Whisper loop.
    grams = Counter(tuple(words[i:i + 3]) for i in range(len(words) - 2))
    if grams and grams.most_common(1)[0][1] >= 4:
        return "invented"
    seen = _words(browser_text)
    if len(seen) >= MIN_BROWSER_WORDS:
        mine = set(words)
        overlap = sum(w in mine for w in seen) / len(seen)
        if overlap < MIN_OVERLAP:
            return "mismatch"
    return None


@dataclass
class Result:
    text: str
    source: str                      # "whisper", "browser" or "none"
    fallback: str | None = None      # a REASONS key when Whisper was not used
    detail: str = ""
    whisper_text: str | None = field(default=None, repr=False)

    def message(self) -> dict[str, Any]:
        out = {"type": "transcript", "text": self.text, "source": self.source}
        if self.fallback:
            out.update(fallback=self.fallback, reason=REASONS[self.fallback], detail=self.detail)
        return out


def answer_text(audio: bytes, filename: str, browser_text: str, voiced_ms: float | None, prompt: str = "",
                whisper: Callable[..., str] = transcribe) -> Result:
    """The answer's text: Whisper's when it can be trusted, the browser's otherwise."""
    browser_text = (browser_text or "").strip()

    def fall_back(reason: str, detail: str = "", whisper_text: str | None = None) -> Result:
        log.warning("speech to text fell back to the browser: %s%s", REASONS[reason], f" ({detail})" if detail else "")
        return Result(browser_text, "browser" if browser_text else "none", reason, detail, whisper_text)

    if voiced_ms is not None and voiced_ms < MIN_VOICED_MS:
        return fall_back("silence", f"{int(voiced_ms)} ms of sound")
    try:
        text = whisper(audio, filename, prompt=prompt)
    except TranscribeError as exc:
        return fall_back("limit" if "429" in str(exc) else "error", str(exc))
    problem = suspect(text, browser_text, voiced_ms)
    if problem:
        return fall_back(problem, text[:120], text)
    if not text and browser_text:
        return fall_back("error", "Whisper returned no text")
    return Result(text, "whisper" if text else "none")
