"""The human calibration kit: pick answers, export them for judges, read the scores back.

The answer set and its hidden key (which answers are synthetic, and which
session and turns each real one came from) live in Supabase in
calibration_answers. Judges only ever get what export writes: the answer
id, the question and the answer text. No scores, no names, nothing that
shows which answers are synthetic.

Human scores go to human_scores, one row per judge and answer. Importing
a judge's sheet again replaces their rows, so it never counts twice.
"""

from __future__ import annotations

import csv
import io
import random
import re
from pathlib import Path
from typing import Any

from app.calibration.synthetic import SYNTHETIC
from app.grading.grader import CONTEXT_KINDS, GRADED_STATUSES, _name_pattern
from app.memory.skills import DIMENSIONS
from app.settings import REPO_ROOT
from app.storage.supabase_store import Store

KIT_DIR = REPO_ROOT / "docs" / "calibration"
SEED = 32  # fixed, so the same pool always gets the same order
TARGET = 20
JUDGE_SHEETS = 3  # you and two friends
SHEET_COLUMNS = ["judge_name", "answer_id", *DIMENSIONS, "note"]
ANSWER_COLUMNS = ["answer_id", "question", "answer"]


class KitError(Exception):
    """The kit cannot be built or a sheet cannot be imported. The message says why."""


# --- picking answers ------------------------------------------------------------------------------


def answer_text(turns: list[tuple[str, str]]) -> str:
    """The answer as judges read it: every turn labelled, follow-ups included."""
    return "\n\n".join(f"{'Candidate' if who == 'candidate' else 'Interviewer'}: {text.strip()}"
                       for who, text in turns)


def real_items(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every answered question in these sessions (practice tests too), name scrubbed."""
    out = []
    for values in sessions:
        plan = {q["bank_id"]: q for q in (values.get("plan") or {}).get("questions", [])}
        name = _name_pattern((values.get("setup") or {}).get("candidate_name") or values.get("candidate_name"))
        for rec in sorted(values.get("questions") or [], key=lambda r: r["position"]):
            q = plan.get(rec["question_id"])
            if q is None or rec["status"] not in GRADED_STATUSES:
                continue
            turns, ids = [], []
            for t in values.get("transcript") or []:
                if t.get("question_id") != q["bank_id"]:
                    continue
                if t["speaker"] == "candidate" and t["kind"] == "answer" and (t.get("text") or "").strip():
                    text = name.sub("the candidate", t["text"]) if name else t["text"]
                    turns.append(("candidate", text))
                    ids.append(t["turn_id"])
                elif t["speaker"] == "interviewer" and t["kind"] in CONTEXT_KINDS:
                    turns.append(("interviewer", t["text"]))
            while turns and turns[-1][0] == "interviewer":  # a follow-up nobody answered
                turns.pop()
            if ids:
                out.append({"question": q["bank_text"], "answer_text": answer_text(turns), "synthetic": False,
                            "session_id": values["session_id"], "question_id": q["bank_id"], "turn_ids": ids})
    return out


def synthetic_items(bank_text: dict[str, str], n: int) -> list[dict[str, Any]]:
    return [{"question": bank_text[s["question_id"]], "answer_text": answer_text(s["turns"]), "synthetic": True,
             "session_id": None, "question_id": s["question_id"], "turn_ids": []} for s in SYNTHETIC[:max(n, 0)]]


def pick(sessions: list[dict[str, Any]], bank_text: dict[str, str], target: int = TARGET) -> list[dict[str, Any]]:
    """All real answers (up to target), then synthetic ones to reach it, shuffled and numbered A01, A02 ..."""
    real = real_items(sessions)[:target]
    items = real + synthetic_items(bank_text, target - len(real))
    random.Random(SEED).shuffle(items)
    width = max(2, len(str(len(items))))
    return [{**it, "answer_id": f"A{i:0{width}d}"} for i, it in enumerate(items, 1)]


def bank_texts() -> dict[str, str]:
    from app.planning.bank import load_bank

    role = load_bank().role("product_manager")
    return {q.id: q.text for q in role.questions + role.screening_openers}


# --- saving and exporting --------------------------------------------------------------------------


def save(store: Store, user_id: str, items: list[dict[str, Any]], force: bool = False) -> None:
    """Replace the saved set. Refused once judges have scored it, unless force (which drops their scores too)."""
    if store.select("human_scores", user_id, columns="judge") and not force:
        raise KitError("judges have already scored this set; rebuilding would renumber the answers. "
                       "Use calibration export to rewrite the files, or --force to start over (deletes the scores)")
    for old in store.select("human_scores", user_id, columns="judge,answer_id"):  # only reached with force
        store.delete("human_scores", user_id, {"judge": old["judge"], "answer_id": old["answer_id"]})
    for old in store.select("calibration_answers", user_id, columns="answer_id"):
        store.delete("calibration_answers", user_id, {"answer_id": old["answer_id"]})
    store.upsert("calibration_answers", [{"user_id": user_id, **it} for it in items])


def load(store: Store, user_id: str) -> list[dict[str, Any]]:
    return sorted(store.select("calibration_answers", user_id), key=lambda r: r["answer_id"])


def _csv_text(columns: list[str], rows: list[dict[str, Any]]) -> str:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n")
    w.writeheader()
    for r in rows:
        w.writerow({c: r.get(c, "") for c in columns})
    return buf.getvalue()


def export(items: list[dict[str, Any]], folder: Path = KIT_DIR, sheets: int = JUDGE_SHEETS) -> list[Path]:
    """Write answers.csv, answers.md and one blank score sheet per judge. Only id, question and answer leave."""
    folder.mkdir(parents=True, exist_ok=True)
    shown = [{"answer_id": it["answer_id"], "question": it["question"], "answer": it["answer_text"]} for it in items]
    written = []
    path = folder / "answers.csv"
    # utf-8 with a BOM so Excel shows quotes and dashes properly
    path.write_text(_csv_text(ANSWER_COLUMNS, shown), encoding="utf-8-sig")
    written.append(path)
    md = ["# Answers to score", "",
          f"{len(shown)} answers. Score each one on its own, with the guide next to you.", ""]
    for r in shown:
        md += [f"## {r['answer_id']}", "", f"**Question:** {r['question']}", ""]
        for block in r["answer"].split("\n\n"):
            who, _, text = block.partition(": ")
            md += [f"**{who}:** {text}", ""]
    path = folder / "answers.md"
    path.write_text("\n".join(md), encoding="utf-8")
    written.append(path)
    for n in range(1, sheets + 1):
        path = folder / f"scores_judge{n}.csv"
        path.write_text(_csv_text(SHEET_COLUMNS, [{"answer_id": r["answer_id"]} for r in shown]),
                        encoding="utf-8-sig")
        written.append(path)
    return written


# --- reading filled sheets back -----------------------------------------------------------------------


def _read_rows(path: Path, columns: list[str] = SHEET_COLUMNS,
               required: list[str] | None = None) -> list[dict[str, str]]:
    """Rows of a CSV saved by Excel or anything else, keyed by our column names."""
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise KitError(f"{path.name}: cannot read the file (save it as CSV)")
    first = text.splitlines()[0] if text.strip() else ""
    delimiter = ";" if first.count(";") > first.count(",") else ","  # Excel in some countries uses ;
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)
    if not reader.fieldnames:
        raise KitError(f"{path.name}: the file is empty")
    fields = {f.strip().lower(): f for f in reader.fieldnames if f}
    missing = [c for c in (required if required is not None else columns[:-1]) if c not in fields]
    if missing:
        raise KitError(f"{path.name}: missing columns {', '.join(missing)} (keep the header row as it was)")
    return [{c: (row.get(fields[c]) or "").strip() if c in fields else "" for c in columns} for row in reader]


def _score(value: str) -> int | None:
    """1 to 5 as a whole number ("4" or "4.0"), else None."""
    if not re.fullmatch(r"[1-5](\.0+)?", value):
        return None
    return int(float(value))


def parse_sheet(path: Path, known_ids: set[str], judge: str | None = None) -> tuple[str, list[dict[str, Any]], list[str]]:
    """(judge name, scored rows, answer ids left blank). Raises KitError listing every problem; nothing half-read."""
    rows = _read_rows(path)
    problems: list[str] = []
    names = {r["judge_name"] for r in rows if r["judge_name"]}
    if judge:
        names = {judge.strip()}
    if not names:
        raise KitError(f"{path.name}: write your name in the judge_name column (once is enough)")
    if len({n.lower() for n in names}) > 1:
        raise KitError(f"{path.name}: more than one judge name ({', '.join(sorted(names))}); one sheet per judge")
    name = sorted(names)[0]
    scored, blank, seen = [], [], set()
    for i, r in enumerate(rows, 2):  # row 1 is the header
        aid = r["answer_id"].upper()
        if not aid and not any(r[d] for d in DIMENSIONS):
            continue  # an empty line
        if aid not in known_ids:
            problems.append(f"row {i}: unknown answer id '{r['answer_id']}'")
            continue
        if aid in seen:
            problems.append(f"row {i}: {aid} appears twice")
            continue
        seen.add(aid)
        values = {d: r[d] for d in DIMENSIONS}
        if not any(values.values()):
            blank.append(aid)
            continue
        bad = [d for d, v in values.items() if _score(v) is None]
        if bad:
            problems.append(f"row {i} ({aid}): " + ", ".join(
                f"{d} '{values[d]}'" if values[d] else f"{d} is empty" for d in bad) + " (each score is 1 to 5)")
            continue
        scored.append({"answer_id": aid, **{d: _score(v) for d, v in values.items()},
                       "note": r["note"] or None})
    blank += sorted(known_ids - seen)
    if problems:
        raise KitError(f"{path.name}: nothing imported, fix these first:\n  " + "\n  ".join(problems))
    return name, scored, sorted(set(blank))


def import_sheet(store: Store, user_id: str, path: Path, judge: str | None = None) -> dict[str, Any]:
    """Check a filled sheet, then replace that judge's saved scores with it."""
    known = {r["answer_id"] for r in store.select("calibration_answers", user_id, columns="answer_id")}
    if not known:
        raise KitError("there is no calibration set yet (run: calibration build)")
    name, scored, blank = parse_sheet(path, known, judge)
    for old in store.select("human_scores", user_id, eq={"judge": name}, columns="answer_id"):
        store.delete("human_scores", user_id, {"judge": name, "answer_id": old["answer_id"]})
    store.upsert("human_scores", [{"user_id": user_id, "judge": name, **r} for r in scored])
    return {"judge": name, "scored": len(scored), "blank": blank, "total": len(known)}


def status(store: Store, user_id: str) -> dict[str, Any]:
    answers = load(store, user_id)
    by_judge: dict[str, set[str]] = {}
    for r in store.select("human_scores", user_id, columns="judge,answer_id"):
        by_judge.setdefault(r["judge"], set()).add(r["answer_id"])
    ids = {a["answer_id"] for a in answers}
    return {"answers": len(answers), "real": sum(1 for a in answers if not a["synthetic"]),
            "judges": {j: {"scored": len(s), "missing": sorted(ids - s)} for j, s in sorted(by_judge.items())}}
