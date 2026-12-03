"""The story extractor: resume bullets in, draft STAR stories out.

The planner model groups bullets from one job into stories. Code then
checks every story the same way the experience round checks its questions:
- every cited bullet exists and sits under a job heading (not the summary,
  skills or education)
- all cited bullets come from the same job
- every number and every name is in the cited bullets or their job heading
A situation, action or result the resume does not cover is never filled
in: it goes into needs_detail, and code adds it there if the model left
the field empty.

A reply with problems gets one retry that lists them. After that, stories
that still break a rule are dropped with a note, and the rest are kept.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError, field_validator

from app.models import describe_error
from app.planning.planner import _DATES, ResumeLines, _known_name, _names, _numbers
from app.research.brief import _estimate, _extract_json, _reply_text, _was_cut_off

log = logging.getLogger("mock_interviewer.stories")
token_log = logging.getLogger("mock_interviewer.tokens")

MAX_STORIES = 10
MAX_BULLETS_PER_STORY = 4
STAR_FIELDS = ("situation", "action", "result")
MIN_FIELD_WORDS = 4  # shorter than this is not really a situation, action or result

SYSTEM_PROMPT = f"""You turn a resume into interview stories in the STAR shape (situation, action, result).

Rules:
1. Write up to {MAX_STORIES} stories. Each story cites 1 to {MAX_BULLETS_PER_STORY} resume items (like "R5") in "source_bullets". Cite only items under a job heading, never the summary, skills or education.
2. Group bullets into one story only when they are the same piece of work in the same job. Never mix jobs in one story.
3. Use ONLY facts from the cited items and the ## job heading above them. Never invent a number, name, tool, outcome, trade-off or the candidate's exact role.
4. If the resume does not say something a good story needs (the candidate's own part, the decision or trade-off, the outcome, how it was measured), leave that field empty or short and add a plain note to "needs_detail", like "result: the outcome is not in the resume".
5. "metrics" lists numbers exactly as the cited items give them. "tags" are 2 to 5 short lowercase topics, like "payments" or "stakeholder management".
6. Title: a few plain words naming the work, like "Streamly Rooms launch".

Reply with JSON only, in exactly this shape:
{{"stories": [{{"title": "...", "source_bullets": ["R5", "R6"], "situation": "...", "action": "...", "result": "...", "metrics": ["..."], "tags": ["..."], "needs_detail": ["..."]}}]}}"""

RETRY_TEXT = ("Your last reply could not be fully used: {problems}. Reply again with JSON only, in the same shape, "
              "following every rule. Use only facts from each story's cited items.")


class DraftStory(BaseModel):
    title: str = Field(min_length=2)
    source_bullets: list[str]
    situation: str = ""
    action: str = ""
    result: str = ""
    metrics: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    needs_detail: list[str] = Field(default_factory=list)
    job_heading: str = ""

    @field_validator("source_bullets", mode="before")
    @classmethod
    def _ids(cls, v):
        v = [v] if isinstance(v, str) else (v or [])
        out = []
        for x in v:
            x = str(x).strip().upper()
            out.append(f"R{x}" if x.isdigit() else x)
        return out

    @field_validator("metrics", "tags", "needs_detail", mode="before")
    @classmethod
    def _list(cls, v):
        if v is None or v == "":
            return []
        return [v] if isinstance(v, str) else [str(x) for x in v]

    @field_validator("situation", "action", "result", mode="before")
    @classmethod
    def _text(cls, v):
        return "" if v is None else str(v).strip()


class _Reply(BaseModel):
    stories: list[DraftStory]


def _resume_message(lines: ResumeLines) -> str:
    return ("Resume (lines starting with ## are headings and cannot be cited; job headings carry dates):\n"
            f"{lines.prompt_text()}")


def story_problem(story: DraftStory, lines: ResumeLines) -> str | None:
    """Why a story breaks a rule, or None if it can stay."""
    if not story.source_bullets:
        return "it cites no resume item"
    missing = [b for b in story.source_bullets if b not in lines]
    if missing:
        return f"it cites {', '.join(missing)}, which is not a resume item"
    if len(story.source_bullets) > MAX_BULLETS_PER_STORY:
        return f"it cites more than {MAX_BULLETS_PER_STORY} items"
    headings = {lines[b].heading for b in story.source_bullets}
    if len(headings) > 1:
        return "it mixes items from different jobs"
    heading = headings.pop()
    if not _DATES.search(heading):
        return "it cites an item that is not under a job (summary, skills or education)"
    allowed = " ".join([*(lines[b].text for b in story.source_bullets), heading])
    told = " ".join([story.title, story.situation, story.action, story.result, *story.metrics, *story.tags])
    extra = _numbers(told) - _numbers(allowed)
    if extra:
        return f"it used a number not in its cited items ({', '.join(sorted(extra))})"
    body = " ".join([story.situation, story.action, story.result, *story.metrics])
    unknown = sorted(n for n in _names(body) if not _named(n, allowed))
    # Titles are often in Title Case ("Streamly Rooms Launch"), so a title word
    # may also come from the story's own checked text ("launched").
    unknown += sorted(n for n in _names(story.title, first_words=True)
                      if not _named(n, allowed) and not _named(n, body) and n not in unknown)
    if unknown:
        return f"it used a name not in its cited items ({', '.join(unknown)})"
    return None


def _named(name: str, text: str) -> bool:
    """A name is known when it, or every part of a hyphenated name ("AI-driven"), is in the text."""
    parts = [p for p in name.split("-") if p]
    return _known_name(name, text) or (len(parts) > 1 and all(_known_name(p, text) or p.islower() for p in parts))


def fill_needs_detail(story: DraftStory) -> DraftStory:
    """An empty or very short situation, action or result is listed in needs_detail, never filled in."""
    noted = " ".join(story.needs_detail).lower()
    for field in STAR_FIELDS:
        if len(getattr(story, field).split()) < MIN_FIELD_WORDS and field not in noted:
            story.needs_detail.append(f"{field}: not in the resume")
    return story


def _check(reply: _Reply, lines: ResumeLines) -> tuple[list[DraftStory], list[tuple[int, str]]]:
    good, bad = [], []
    for i, story in enumerate(reply.stories[:MAX_STORIES], 1):
        problem = story_problem(story, lines)
        if problem:
            bad.append((i, f"story {i} ({story.title}): {problem}"))
            continue
        story.job_heading = lines[story.source_bullets[0]].heading
        good.append(fill_needs_detail(story))
    return good, bad


def extract_stories(resume_text: str, chat_factory: Callable[[], Any] | None = None) -> tuple[list[DraftStory], list[str]]:
    """Draft stories from the resume, plus notes on anything dropped. Raises nothing for bad replies."""
    from app.planning.planner import resume_lines

    if chat_factory is None:
        from app.models import get_chat

        def chat_factory():
            return get_chat("planner", json_mode=True)

    lines = resume_lines(resume_text)
    base = [SystemMessage(SYSTEM_PROMPT), HumanMessage(_resume_message(lines))]
    token_log.info("story prompt ~%d tokens, %d resume items", _estimate(SYSTEM_PROMPT + base[1].content), len(lines))
    chat = chat_factory()
    messages, notes = base, []
    best: list[DraftStory] = []
    for attempt in range(2):
        try:
            reply = chat.invoke(messages)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"The model could not be reached ({describe_error(exc)}).")
            break
        if _was_cut_off(reply):
            problems = ["it was cut off by the length limit; write fewer, shorter stories"]
        else:
            try:
                parsed = _Reply.model_validate(_extract_json(_reply_text(reply)))
            except (ValueError, ValidationError):
                parsed, problems = None, ["it was not valid JSON in the required shape"]
            if parsed is not None:
                good, bad = _check(parsed, lines)
                if len(good) >= len(best):
                    best, dropped = good, [b for _, b in bad]
                problems = [b for _, b in bad] or ([] if good else ["it had no stories"])
                if not problems:
                    return good, notes
        log.warning("story attempt %d: %s", attempt + 1, "; ".join(problems))
        messages = base + [HumanMessage(RETRY_TEXT.format(problems="; ".join(problems)))]
    if best:
        notes += [f"Dropped {d}." for d in dropped]
    elif not notes:
        notes.append("The model gave no usable stories, even after a retry.")
    return best, notes
