"""The debrief at the end of a session, built from the grader's scores.

Code builds almost all of it: the summary, your top 2 strengths and top 2
fixes (each with a checked quote) and the story suggestions line. One
model call writes the outline of a stronger answer for your weakest
answer, and that outline may use only facts from one approved story. Code
checks every number and name in it against the story; a failed check gets
one retry, then a plain outline built from the story's own fields.
"""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, ValidationError, field_validator

from app.grading.grader import DIMENSIONS, trusted
from app.models import describe_error, get_chat
from app.planning.planner import _names, _numbers, _same_word
from app.research.brief import _extract_json, _reply_text

log = logging.getLogger("mock_interviewer.grader")

TOP_N = 2
MAX_OUTLINE_POINTS = 5
NO_STORY = "no matching story"

OUTLINE_PROMPT = """You help a candidate prepare a stronger answer to one interview question.

You get the question, what was weak in their answer and one story from their own approved story bank. Write a short outline of a stronger answer, 3 to 5 points, in the order they should say it.

Rules:
- Use only facts that are in the story. Do not add numbers, names, companies, tools or results that are not in it.
- If the story has no number for something, say what kind of evidence to give, without making one up.
- Each point is one plain sentence, written to the candidate ("Start with...", "Say what you decided...").
- Fix the weak parts first.

Reply with JSON only:
{"outline": ["first point", "second point", "third point"]}"""

OUTLINE_RETRY = ("Your outline uses things that are not in the story: {problems}. Write it again using only facts "
                 "from the story. Reply with JSON only, same shape.")


class _Outline(BaseModel):
    outline: list[str]

    @field_validator("outline", mode="before")
    @classmethod
    def _list(cls, v):
        return [v] if isinstance(v, str) else v


# --- picking scores -----------------------------------------------------------------------------


def _items(grades: dict[str, Any], only_trusted: bool = True) -> list[dict[str, Any]]:
    out = []
    for q in grades["questions"]:
        for d, s in (q.get("scores") or {}).items():
            if only_trusted and not trusted(s):
                continue
            out.append({"question_id": q["question_id"], "position": q["position"], "dimension": d,
                        "score": s["score"], "reason": s["reason"], "quote": s.get("quote"),
                        "turn_id": s.get("turn_id")})
    return out


def _pick(items: list[dict[str, Any]], n: int, skip: list[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """The first n items, with a different dimension each where possible."""
    taken = {(i["question_id"], i["dimension"]) for i in skip}
    pool = [i for i in items if (i["question_id"], i["dimension"]) not in taken]
    out: list[dict[str, Any]] = []
    for i in pool:
        if len(out) < n and i["dimension"] not in {o["dimension"] for o in out}:
            out.append(i)
    for i in pool:  # fewer dimensions than n: repeat one
        if len(out) < n and i not in out:
            out.append(i)
    return out


def averages(grades: dict[str, Any]) -> dict[str, float]:
    sums: dict[str, list[int]] = {}
    for i in _items(grades):
        sums.setdefault(i["dimension"], []).append(i["score"])
    return {d: round(sum(v) / len(v), 1) for d in DIMENSIONS if (v := sums.get(d))}


def weakest_question(grades: dict[str, Any]) -> dict[str, Any] | None:
    """The graded question with the lowest average (checked scores first; all scores if none are checked)."""
    best = None
    for q in grades["questions"]:
        scores = q.get("scores") or {}
        good = [s["score"] for s in scores.values() if trusted(s)] or [s["score"] for s in scores.values()]
        if not good:
            continue
        avg = sum(good) / len(good)
        if best is None or avg < best[0]:
            best = (avg, q)
    if best is None:
        return None
    return {**best[1], "average": round(best[0], 1)}


# --- the stronger answer outline ------------------------------------------------------------------


def _answer_text(values: dict[str, Any], question_id: str) -> str:
    return " ".join(t["text"] for t in values.get("transcript") or []
                    if t["speaker"] == "candidate" and t.get("question_id") == question_id and t["kind"] == "answer")


def pick_story(bank, question_text: str, answer: str) -> tuple[dict[str, Any] | None, str]:
    """The approved story to build on: the one you told, else the best fit for the question, else none."""
    from app.stories.bank import FIT_MIN, USED_MIN

    if answer.strip():
        used = bank.search(answer, k=1)
        if used and used[0]["similarity"] >= USED_MIN:
            return bank.get(used[0]["story_id"]), "the story you told"
    fit = bank.search(question_text, k=1)
    if fit and fit[0]["similarity"] >= FIT_MIN:
        return bank.get(fit[0]["story_id"]), "the closest story to this question"
    closest = f" (the closest scored {fit[0]['similarity']:.2f}, a match needs {FIT_MIN:.2f})" if fit else ""
    return None, NO_STORY + closest


def story_facts(story: dict[str, Any]) -> str:
    parts = [f"Title: {story.get('title', '')}", f"Situation: {story.get('situation', '')}",
             f"Action: {story.get('action', '')}", f"Result: {story.get('result', '')}"]
    if story.get("metrics"):
        parts.append("Metrics: " + "; ".join(story["metrics"]))
    return "\n".join(parts)


def outline_problems(outline: list[str], story: dict[str, Any], question_text: str) -> list[str]:
    """Numbers and names in the outline that are not in the story (or the question)."""
    source = story_facts(story) + "\n" + question_text
    numbers, names = _numbers(source), _names(source, first_words=True)
    lowered = source.lower()
    problems = []
    for point in outline:
        for n in sorted(_numbers(point) - numbers):
            problems.append(f'the number "{n}"')
        for w in sorted(_names(point)):
            if w.lower() in lowered or any(_same_word(w, k) for k in names):
                continue
            problems.append(f'the name "{w}"')
    return list(dict.fromkeys(problems))


def code_outline(story: dict[str, Any]) -> list[str]:
    """A plain outline from the story's own fields, when the model's outline cannot be used."""
    out = []
    if story.get("situation"):
        out.append(f"Set the scene in one line: {story['situation']}")
    if story.get("action"):
        out.append(f"Say what you personally did and decided: {story['action']}")
    if story.get("result"):
        out.append(f"End with the result: {story['result']}")
    if story.get("metrics"):
        out.append("Give the numbers: " + "; ".join(story["metrics"]))
    return out


def _outline_message(question_text: str, fixes: list[dict[str, Any]], story: dict[str, Any]) -> str:
    weak = "\n".join(f"- {DIMENSIONS[f['dimension']]} ({f['score']} of 5): {f['reason']}" for f in fixes) or "- (none)"
    return f"Question: {question_text}\n\nWhat was weak:\n{weak}\n\nThe story:\n{story_facts(story)}"


def write_outline(question_text: str, fixes: list[dict[str, Any]], story: dict[str, Any],
                  chat_factory: Callable) -> tuple[list[str], str]:
    """(outline, who wrote it). Falls back to code_outline if the model fails or adds facts twice."""
    try:
        chat = chat_factory()
    except Exception as exc:  # noqa: BLE001
        log.warning("outline model unavailable: %s", describe_error(exc))
        return code_outline(story), "code (no model)"
    base = [SystemMessage(OUTLINE_PROMPT), HumanMessage(_outline_message(question_text, fixes, story))]
    messages = base
    for _ in range(2):
        try:
            reply = chat.invoke(messages)
            outline = [p.strip() for p in _Outline.model_validate(_extract_json(_reply_text(reply))).outline
                       if str(p).strip()][:MAX_OUTLINE_POINTS]
        except Exception as exc:  # noqa: BLE001
            log.warning("outline reply unusable: %s", str(exc).splitlines()[0][:200] if str(exc) else exc)
            break
        if not outline:
            break
        problems = outline_problems(outline, story, question_text)
        if not problems:
            used = getattr(chat, "last_used", None)
            return outline, used.label() if used is not None else "model"
        log.warning("outline added facts: %s", "; ".join(problems))
        messages = base + [HumanMessage(OUTLINE_RETRY.format(problems=", ".join(problems)))]
    return code_outline(story), "code (the model's outline did not pass the fact check)"


# --- the whole debrief ----------------------------------------------------------------------------


def suggestions_line(suggestions: list[dict[str, Any]], reason: str | None) -> str:
    if suggestions:
        return "Story suggestions: " + " ".join(s["text"] for s in suggestions)
    return f"No story suggestions: {reason or 'none found'}."


def build_debrief(values: dict[str, Any], grades: dict[str, Any], *, bank=None,
                  suggestions: list[dict[str, Any]] | None = None, suggestions_reason: str | None = None,
                  chat_factory: Callable | None = None) -> dict[str, Any]:
    """The debrief as plain JSON, saved in sessions.debrief."""
    chat_factory = chat_factory or (lambda: get_chat("grader", json_mode=True))
    questions = grades["questions"]
    graded = [q for q in questions if q["status"] == "graded"]
    avgs = averages(grades)
    items = _items(grades)
    strengths = _pick(sorted(items, key=lambda i: (-i["score"], i["position"])), TOP_N)
    fixes = _pick(sorted(items, key=lambda i: (i["score"], i["position"])), TOP_N, skip=strengths)
    low = sum(1 for q in graded for s in q["scores"].values() if s.get("low_confidence"))

    summary = [f"Graded {len(graded)} of {len(questions)} questions."]
    if avgs:
        summary.append("Average scores: " + ", ".join(f"{DIMENSIONS[d]} {v}" for d, v in avgs.items()) + ".")
        # Named only when one dimension stands alone at the top or bottom; a tie names nothing.
        tops = [d for d, v in avgs.items() if v == max(avgs.values())]
        bottoms = [d for d, v in avgs.items() if v == min(avgs.values())]
        if len(tops) == 1 and tops != bottoms:
            summary.append(f"Strongest: {DIMENSIONS[tops[0]]}.")
        if len(bottoms) == 1 and tops != bottoms:
            summary.append(f"Weakest: {DIMENSIONS[bottoms[0]]}.")
    not_answered = [q for q in questions if q["status"] != "graded"]
    if not_answered:
        summary.append("Not answered: " + ", ".join(f"Q{q['position']}" for q in not_answered) + ".")
    if low:
        summary.append(f"{low} score(s) are low confidence: their quote could not be checked, so they do not count "
                       "in your skills.")

    weakest = weakest_question(grades)
    weak_part = None
    if weakest:
        q_fixes = sorted(
            [{"dimension": d, **s} for d, s in weakest["scores"].items()], key=lambda s: s["score"])[:TOP_N]
        weak_part = {"question_id": weakest["question_id"], "position": weakest["position"],
                     "bank_text": weakest["bank_text"], "average": weakest["average"],
                     "story_id": None, "story_title": None, "story_why": NO_STORY, "outline": [], "outline_by": None}
        if bank is None:
            weak_part["story_why"] = NO_STORY + " (the story bank could not be read)"
        else:
            try:
                story, why = pick_story(bank, weakest["bank_text"], _answer_text(values, weakest["question_id"]))
            except Exception as exc:  # noqa: BLE001  Supabase or Ollama down
                story, why = None, f"{NO_STORY} (stories could not be searched: {describe_error(exc)})"
            weak_part["story_why"] = why
            if story:
                outline, by = write_outline(weakest["bank_text"], q_fixes, story, chat_factory)
                weak_part.update(story_id=story["story_id"], story_title=story["title"], outline=outline,
                                 outline_by=by)

    return {"summary": " ".join(summary), "averages": avgs, "strengths": strengths, "fixes": fixes,
            "weakest": weak_part, "not_answered": [{"question_id": q["question_id"], "position": q["position"]}
                                                    for q in not_answered],
            "low_confidence": low, "suggestions_line": suggestions_line(suggestions or [], suggestions_reason),
            "graded_by": grades["graded_by"], "graded_at": grades["graded_at"]}


# --- showing it -------------------------------------------------------------------------------------


def _quote_line(i: dict[str, Any]) -> str:
    quote = f'"{i["quote"]}" ({i["turn_id"]})' if i.get("quote") else "(no checked quote)"
    return f"    Q{i['position']}, {DIMENSIONS[i['dimension']]} {i['score']} of 5: {i['reason']}\n      {quote}"


def format_debrief(debrief: dict[str, Any], grades: dict[str, Any] | None = None) -> str:
    lines = ["Debrief", f"  {debrief['summary']}"]
    if grades:
        lines.append("\n  Scores per question (S structure, D depth, I impact, O own role, C communication):")
        for q in grades["questions"]:
            if q["status"] != "graded":
                lines.append(f"    Q{q['position']} {q['question_id']}: not answered ({q.get('question_status')})")
                continue
            s = q["scores"]
            marks = "  ".join(f"{d[0].upper()} {s[d]['score']}{'?' if s[d].get('low_confidence') else ''}"
                              for d in DIMENSIONS if d in s)
            lines.append(f"    Q{q['position']} {q['question_id']}: {marks}")
        if any(s.get("low_confidence") for q in grades["questions"] for s in (q.get("scores") or {}).values()):
            lines.append("    ? = low confidence, the quote could not be checked")
    lines.append("\n  Top strengths:")
    lines += [_quote_line(i) for i in debrief["strengths"]] or ["    none with a checked quote"]
    lines.append("\n  Top fixes:")
    lines += [_quote_line(i) for i in debrief["fixes"]] or ["    none with a checked quote"]
    w = debrief.get("weakest")
    if w:
        lines.append(f"\n  Weakest answer: Q{w['position']} ({w['average']} of 5 on average): {w['bank_text']}")
        if w.get("story_title"):
            lines.append(f"  A stronger answer, from {w['story_why']}: {w['story_title']}")
            lines += [f"    {n}. {p}" for n, p in enumerate(w["outline"], 1)]
            if w.get("outline_by", "").startswith("code"):
                lines.append(f"    (outline by {w['outline_by']})")
        else:
            lines.append(f"  A stronger answer: {w['story_why']}.")
    lines.append(f"\n  {debrief['suggestions_line']}")
    lines.append(f"\n  Graded by {debrief['graded_by']} at {debrief['graded_at'][:16].replace('T', ' ')} UTC.")
    return "\n".join(lines)
