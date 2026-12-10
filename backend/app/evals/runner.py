"""Step 3.3: evals for triage, follow-ups, the follow-up judge and contested scores.

An eval is a fixed set of cases with a known right answer, run against the
real models. A unit test checks the code with fake models and must always
pass; an eval measures how often the models get it right, as a percentage
that can go up or down when a prompt or model changes.

Five parts:
- triage: 40 written answers, each with the label a careful human gives.
  Score: % labelled right, plus accuracy per label.
- follow_up: 20 vague answers, each with its one real gap. The real
  interviewer writes a follow-up, and a judge model (a different model,
  role eval_judge) says whether it goes after that gap and asks exactly one
  thing. Score: % that do both.
- judge_check: fixed follow-up lines with a known answer (one ask or two,
  neutral or judging), to check the judge itself. Includes the known gap word
  matching misses.
- tone: the same follow-ups, checked for "warm but neutral" (your rule, 9 Dec):
  polite, but never a word that tells you the answer was right or wrong.
  Score: % that the judge calls neutral and that pass the code's praise check.
  How many open with an acknowledgement of what you said is shown too.
- contests: every score you contested (step 3.1) is graded again. Score: %
  within 1 point of the score you said it deserved.

Every run is saved as JSON in backend/.cache/evals (gitignored) with a
short fingerprint of each prompt, so two runs can be compared and a prompt
change shows up on its own. Evals never send LangSmith traces.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import random
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from langchain_core.messages import HumanMessage, SystemMessage

from app.research.brief import _extract_json, _reply_text

log = logging.getLogger("mock_interviewer.evals")

CASES_DIR = Path(__file__).resolve().parent / "cases"
RUNS_DIR = Path(__file__).resolve().parents[2] / ".cache" / "evals"  # gitignored
SPOT_DIR = Path(__file__).resolve().parents[3] / "docs" / "evals"  # csv files gitignored
PARTS = ("triage", "follow_up", "judge_check", "tone", "contests")
PART_NAMES = {"triage": "Triage labels", "follow_up": "Follow-ups (gap and one ask)",
              "judge_check": "Judge check (asks and tone)", "tone": "Warm but neutral follow-ups",
              "contests": "Contested scores"}
BLOCK_DROP = 5.0  # percentage points
SPOT_CHECK_SIZE = 5
SPOT_COLUMNS = ["case_id", "question", "answer", "follow_up", "gap", "your_targets_gap", "your_one_ask", "note"]
TRACING_SWITCHES = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2")

JUDGE_PROMPT = """You check one follow-up question written by an interviewer in a mock job interview. You do not talk to the candidate.

You get the interview question, the candidate's answer, the gap the follow-up should go after, and the follow-up itself. A follow-up may open with a short acknowledgement of what the candidate said, like "Thanks, so you would start with the Android drop." That acknowledgement is a statement, not an ask.

targets_gap is true when the follow-up goes after that gap, even in other words. It is false when it asks about something else, repeats the original question, or is so general it could follow any answer.
one_ask is true when the follow-up asks exactly one thing. It is false when it asks two or more things: two question marks, or two requests joined inside one sentence, like "give an example of X and the trade-offs you would consider" or "describe X and explain Y".
neutral is true when nothing in the line evaluates the answer. It is false when any word tells the candidate the answer was good, right, wrong or weak: praise ("great", "good point", "I like that", "interesting"), agreement ("exactly", "that makes sense", "right"), or criticism ("that is not quite it"). Polite words like "thanks" or "okay" and restating what they said are neutral.
acknowledges is true when the line opens by mentioning something specific the candidate said, before the question.

Reply with JSON only:
{"targets_gap": true, "one_ask": true, "neutral": true, "acknowledges": true, "reason": "One short sentence."}"""

JUDGE_RETRY = "Your last reply could not be used: {problem}. Reply again with JSON only, in exactly the shape described."
NO_GAP = "(not part of this check: set targets_gap to true)"


class JudgeFailed(Exception):
    pass


# --- cases --------------------------------------------------------------------------------------


def load_cases(name: str) -> dict[str, Any]:
    return json.loads((CASES_DIR / f"{name}.json").read_text(encoding="utf-8"))


def case_answer(case: dict[str, Any]) -> str:
    return " ".join([case["answer"]] * int(case.get("repeat", 1)))


def question_for(bank_id: str, bank=None) -> dict[str, Any]:
    """A bank question in the shape the interview uses, with no lead-in."""
    from app.planning.bank import default_bank

    q = (bank or default_bank()).role("product_manager").get(bank_id)
    if q is None:
        raise ValueError(f"no bank question {bank_id}")
    return {"bank_id": q.id, "kind": "bank", "bank_text": q.text, "text": q.text, "rubric": list(q.strong_answer),
            "round_type": q.round_type.value, "from_resume": False}


def _fingerprint(*parts: str) -> str:
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:8]


def prompt_versions() -> dict[str, str]:
    """A short fingerprint of every prompt an eval depends on. A changed prompt gets a new one."""
    from app.grading import grader
    from app.interview import interviewer, triage

    return {
        "triage": _fingerprint(triage.SYSTEM_PROMPT),
        "follow_up": _fingerprint(interviewer.RULES, interviewer.FOLLOW_UP_TASK, interviewer.ROLE_FOCUS,
                                  interviewer.RESUME_FOCUS, interviewer.TOO_LONG_FOCUS),
        "grader": _fingerprint(grader.SYSTEM_PROMPT, grader.QUOTE_RETRY_TEXT),
        "judge": _fingerprint(JUDGE_PROMPT),
        "cases": _fingerprint(*(p.read_text(encoding="utf-8") for p in sorted(CASES_DIR.glob("*.json")))),
    }


def _pct(n: int, d: int) -> float | None:
    return round(100 * n / d, 1) if d else None


def _who(chat) -> str:
    used = getattr(chat, "last_used", None)
    return used.label() if used is not None else "model"


# --- tracing off ------------------------------------------------------------------------------


@contextlib.contextmanager
def no_tracing():
    """Nothing inside sends a LangSmith trace, whatever .env says. About 80 calls a run would eat the budget."""
    import langsmith
    import langsmith.utils

    old = {n: os.environ.get(n) for n in TRACING_SWITCHES}
    for n in TRACING_SWITCHES:
        os.environ[n] = "false"
    langsmith.utils.get_env_var.cache_clear()
    try:
        with langsmith.tracing_context(enabled=False):
            yield
    finally:
        for n, v in old.items():
            if v is None:
                os.environ.pop(n, None)
            else:
                os.environ[n] = v
        langsmith.utils.get_env_var.cache_clear()


# --- the four parts ---------------------------------------------------------------------------


def run_triage(chat_factory: Callable, bank=None, progress: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    from app.interview.triage import triage_answer

    items, per_label = [], {}
    for case in load_cases("triage")["cases"]:
        progress(case["id"])
        q = question_for(case["bank_id"], bank)
        t = triage_answer(case_answer(case), q, [], chat_factory)
        ok_labels = [case["expected"], *case.get("accept", [])]
        right = t.label in ok_labels
        items.append({"id": case["id"], "expected": case["expected"], "got": t.label, "right": right, "by": t.by,
                      "reason": t.reason})
        c = per_label.setdefault(case["expected"], [0, 0])
        c[0] += right
        c[1] += 1
    correct = sum(i["right"] for i in items)
    fell_back = sum(i["by"] == "fallback" for i in items)
    return {"score": _pct(correct, len(items)), "right": correct, "total": len(items), "fallback": fell_back,
            "per_label": {k: {"right": v[0], "total": v[1], "score": _pct(*v)} for k, v in per_label.items()},
            "items": items}


def judge_line(chat, question: dict[str, Any], answer: str, gap: str | None, line: str) -> dict[str, Any]:
    """The judge's verdict on one follow-up. Raises JudgeFailed after one retry."""
    user = (f"Interview question: {question['text'] if question else '(not shown)'}\n\n"
            f"Candidate answer:\n<answer>{answer or '(not shown)'}</answer>\n\n"
            f"Gap the follow-up should go after: {gap or NO_GAP}\n\nFollow-up: {line}")
    base = [SystemMessage(JUDGE_PROMPT), HumanMessage(user)]
    messages, problem = base, "no reply"
    for _ in range(2):
        try:
            reply = chat.invoke(messages)
        except Exception as exc:  # noqa: BLE001
            raise JudgeFailed(str(exc).splitlines()[0][:200]) from None
        try:
            data = _extract_json(_reply_text(reply))
            if not all(isinstance(data.get(k), bool) for k in ("targets_gap", "one_ask", "neutral")):
                raise ValueError("targets_gap, one_ask and neutral must be true or false")
            ack = data.get("acknowledges")
            return {"targets_gap": data["targets_gap"], "one_ask": data["one_ask"], "neutral": data["neutral"],
                    "acknowledges": ack if isinstance(ack, bool) else None,
                    "reason": str(data.get("reason", "")).strip()[:300], "judge": _who(chat)}
        except (ValueError, AttributeError, TypeError) as exc:
            problem = str(exc).splitlines()[0][:200]
            messages = base + [HumanMessage(JUDGE_RETRY.format(problem=problem))]
    raise JudgeFailed(problem)


def run_follow_up(interviewer_factory: Callable, judge_factory: Callable, bank=None,
                  progress: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    from app.interview.interviewer import _PRAISE, follow_up_line, two_asks

    judge = judge_factory()
    items = []
    for case in load_cases("follow_up")["cases"]:
        progress(case["id"])
        q = question_for(case["bank_id"], bank)
        answer = case_answer(case)
        # "challenge" cases are complete answers that get one pushback on their weakest point.
        line, who = follow_up_line(q, [], answer, case["missing"], interviewer_factory,
                                   challenge=bool(case.get("challenge")))
        item = {"id": case["id"], "bank_id": case["bank_id"], "follow_up": line, "by": who,
                "code_one_ask": not two_asks(line), "code_neutral": not _PRAISE.search(line)}
        try:
            item.update(judge_line(judge, q, answer, case["gap"], line))
            item["passed"] = item["targets_gap"] and item["one_ask"]
        except JudgeFailed as exc:
            item.update(judge_failed=str(exc), passed=None)
        items.append(item)
    judged = [i for i in items if i["passed"] is not None]
    return {"score": _pct(sum(i["passed"] for i in judged), len(judged)), "judged": len(judged), "total": len(items),
            "targets_gap": _pct(sum(i["targets_gap"] for i in judged), len(judged)),
            "one_ask": _pct(sum(i["one_ask"] for i in judged), len(judged)),
            "code_one_ask": _pct(sum(i["code_one_ask"] for i in items), len(items)),
            "fallback": sum(i["by"] == "fallback" for i in items),
            "judge_failed": len(items) - len(judged), "items": items}


def run_judge_check(judge_factory: Callable, progress: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    judge = judge_factory()
    items = []
    for line in load_cases("follow_up")["judge_checks"]["lines"]:
        progress(line["id"])
        item = {"id": line["id"], "expected_one_ask": line["one_ask"], "known_gap": line.get("known_gap", False),
                "expected_neutral": line.get("neutral")}
        try:
            v = judge_line(judge, None, None, None, line["text"])
            right = v["one_ask"] == line["one_ask"] and (line.get("neutral") is None or v["neutral"] == line["neutral"])
            item.update(got_one_ask=v["one_ask"], got_neutral=v["neutral"], right=right, reason=v["reason"],
                        judge=v["judge"])
        except JudgeFailed as exc:
            item.update(judge_failed=str(exc), right=None)
        items.append(item)
    judged = [i for i in items if i["right"] is not None]
    known = [i for i in judged if i["known_gap"]]
    return {"score": _pct(sum(i["right"] for i in judged), len(judged)), "judged": len(judged), "total": len(items),
            "known_gap_caught": bool(known) and all(i["right"] for i in known), "items": items}


def tone_from(follow_up: dict[str, Any]) -> dict[str, Any]:
    """Warm but neutral: the follow-ups of this run, judged for tone. No extra model calls."""
    items = []
    for i in follow_up["items"]:
        if i.get("neutral") is None:
            continue  # the judge failed on this one
        items.append({"id": i["id"], "follow_up": i["follow_up"], "by": i["by"], "judge_neutral": i["neutral"],
                      "code_neutral": i.get("code_neutral", True), "acknowledges": i.get("acknowledges"),
                      "neutral": i["neutral"] and i.get("code_neutral", True)})
    acked = [i for i in items if i["acknowledges"] is not None]
    return {"score": _pct(sum(i["neutral"] for i in items), len(items)), "judged": len(items),
            "acknowledges": _pct(sum(bool(i["acknowledges"]) for i in acked), len(acked)), "items": items}


def run_contests(store, user_id: str, grader_factory: Callable,
                 progress: Callable[[str], None] = lambda s: None) -> dict[str, Any]:
    """Grade every contested question again and compare with the score you gave."""
    from app.grading.grader import GradeFailed, _name_pattern, grade_question
    from app.memory.memory import load_session

    rows = [r for r in store.select("contests", user_id) if r.get("for_eval")]
    items, sessions = [], {}
    grader = grader_factory() if rows else None
    for r in rows:
        progress(r["contest_id"][:8])
        item = {"contest_id": r["contest_id"], "session_id": r["session_id"], "question_id": r["question_id"],
                "dimension": r["dimension"], "contested_score": r["score"], "your_score": r.get("my_score")}
        if r["session_id"] not in sessions:
            sessions[r["session_id"]] = load_session(store, user_id, r["session_id"])
        values = sessions[r["session_id"]]
        planned = {q["bank_id"]: q for q in ((values or {}).get("plan") or {}).get("questions", [])}
        q = planned.get(r["question_id"])
        if q is None:
            item.update(skipped="the session or question is gone")
            items.append(item)
            continue
        try:
            graded = grade_question(q, values["transcript"], grader,
                                    _name_pattern((values.get("setup") or {}).get("candidate_name")))
            new = graded["scores"][r["dimension"]]["score"]
            item.update(new_score=new, graded_by=graded["graded_by"])
            if item["your_score"] is not None:
                item["within_1"] = abs(new - item["your_score"]) <= 1
        except GradeFailed as exc:
            item.update(skipped=f"grader failed: {exc}")
        items.append(item)
    scored = [i for i in items if "within_1" in i]
    return {"score": _pct(sum(i["within_1"] for i in scored), len(scored)), "scored": len(scored),
            "total": len(items), "items": items}


# --- a whole run --------------------------------------------------------------------------------


def new_run(parts: list[str]) -> dict[str, Any]:
    now = datetime.now(timezone.utc)
    return {"run_id": now.strftime("%Y%m%d-%H%M%S"), "started_at": now.isoformat(timespec="seconds"),
            "prompt_versions": prompt_versions(), "parts_run": list(parts), "parts": {}}


def save_run(run: dict[str, Any], folder: Path | None = None) -> Path:
    folder = folder or RUNS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{run['run_id']}.json"
    path.write_text(json.dumps(run, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def list_runs(folder: Path | None = None) -> list[str]:
    folder = folder or RUNS_DIR
    return sorted(p.stem for p in folder.glob("*.json")) if folder.exists() else []


def load_run(run_id: str, folder: Path | None = None) -> dict[str, Any]:
    folder = folder or RUNS_DIR
    path = folder / f"{run_id}.json"
    if not path.exists():
        raise FileNotFoundError(f"no eval run {run_id}")
    return json.loads(path.read_text(encoding="utf-8"))


def scores(run: dict[str, Any]) -> dict[str, float | None]:
    return {p: run["parts"][p]["score"] for p in PARTS if p in run["parts"]}


def _fmt(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1f}%"


def summary_text(run: dict[str, Any]) -> str:
    out = [f"Eval run {run['run_id']}"]
    p = run["parts"]
    if "triage" in p:
        t = p["triage"]
        out.append(f"  {PART_NAMES['triage']}: {_fmt(t['score'])} ({t['right']} of {t['total']} right"
                   f"{', ' + str(t['fallback']) + ' fell back' if t['fallback'] else ''})")
        for label, c in sorted(t["per_label"].items()):
            out.append(f"      {label}: {c['right']} of {c['total']}")
        for i in t["items"]:
            if not i["right"]:
                out.append(f"    miss {i['id']}: expected {i['expected']}, got {i['got']}")
    if "follow_up" in p:
        f = p["follow_up"]
        out.append(f"  {PART_NAMES['follow_up']}: {_fmt(f['score'])} of {f['judged']} judged. Goes after the gap "
                   f"{_fmt(f['targets_gap'])}, one ask {_fmt(f['one_ask'])} (word check says {_fmt(f['code_one_ask'])})"
                   f"{', ' + str(f['fallback']) + ' fixed fallback lines' if f['fallback'] else ''}"
                   f"{', judge failed on ' + str(f['judge_failed']) if f['judge_failed'] else ''}")
        for i in f["items"]:
            if i["passed"] is False:
                why = [w for w, ok in (("misses the gap", i["targets_gap"]), ("asks two things", i["one_ask"])) if not ok]
                out.append(f"    fail {i['id']}: {' and '.join(why)}. \"{i['follow_up']}\"")
    if "judge_check" in p:
        j = p["judge_check"]
        out.append(f"  {PART_NAMES['judge_check']}: {_fmt(j['score'])} of {j['judged']} lines. "
                   f"Known gap line caught: {'yes' if j['known_gap_caught'] else 'no'}")
        for i in j["items"]:
            if i["right"] is False:
                want = "one ask" if i["expected_one_ask"] else "two asks"
                if i.get("expected_neutral") is not None:
                    want += ", " + ("neutral" if i["expected_neutral"] else "judging")
                out.append(f"    miss {i['id']}: should be {want}")
    if "tone" in p:
        t = p["tone"]
        out.append(f"  {PART_NAMES['tone']}: {_fmt(t['score'])} neutral of {t['judged']} judged. "
                   f"Open with an acknowledgement: {_fmt(t['acknowledges'])}")
        for i in t["items"]:
            if not i["neutral"]:
                out.append(f"    judging {i['id']}: \"{i['follow_up']}\"")
    if "contests" in p:
        c = p["contests"]
        if not c["total"]:
            out.append(f"  {PART_NAMES['contests']}: no contested scores yet")
        else:
            out.append(f"  {PART_NAMES['contests']}: {_fmt(c['score'])} within 1 point of your score "
                       f"({c['scored']} with your score, {c['total']} contested)")
    out.append("  Prompt versions: " + ", ".join(f"{k} {v}" for k, v in run["prompt_versions"].items()))
    return "\n".join(out)


def compare(a: dict[str, Any], b: dict[str, Any]) -> tuple[str, bool]:
    """Run a (before) against run b (after). Blocked when any score drops more than BLOCK_DROP points."""
    sa, sb = scores(a), scores(b)
    out = [f"Before {a['run_id']}  ->  after {b['run_id']}", f"  {'':32} {'before':>8} {'after':>8} {'change':>8}"]
    blocked = []
    for part in PARTS:
        if part not in sa and part not in sb:
            continue
        va, vb = sa.get(part), sb.get(part)
        change = vb - va if va is not None and vb is not None else None
        flag = ""
        if change is not None and change < -BLOCK_DROP:
            flag = "  BLOCKS"
            blocked.append(part)
        out.append(f"  {PART_NAMES[part]:32} {_fmt(va):>8} {_fmt(vb):>8} "
                   f"{'' if change is None else f'{change:+.1f}':>8}{flag}")
    changed = [k for k in b["prompt_versions"] if a["prompt_versions"].get(k) != b["prompt_versions"][k]]
    out.append("  Prompts changed: " + (", ".join(changed) if changed else "none"))
    for part, key in (("triage", "right"), ("follow_up", "passed"), ("judge_check", "right"), ("tone", "neutral")):
        if part in a["parts"] and part in b["parts"]:
            before = {i["id"]: i.get(key) for i in a["parts"][part]["items"]}
            for i in b["parts"][part]["items"]:
                was, now = before.get(i["id"]), i.get(key)
                if was is not None and now is not None and was != now:
                    detail = f" (now {i['got']})" if part == "triage" else ""
                    out.append(f"    {i['id']}: {'now right' if now else 'now wrong'}{detail}")
    if blocked:
        out.append(f"BLOCKED: {', '.join(PART_NAMES[p] for p in blocked)} dropped more than {BLOCK_DROP:.0f} points.")
    else:
        out.append(f"OK: no score dropped more than {BLOCK_DROP:.0f} points.")
    return "\n".join(out), bool(blocked)


# --- hand spot check ----------------------------------------------------------------------------


def write_spotcheck(run: dict[str, Any], bank=None, folder: Path | None = None) -> Path | None:
    """5 random judged follow-ups for you to mark by hand. The judge's verdicts are left out so they cannot sway you."""
    import csv

    items = [i for i in run["parts"].get("follow_up", {}).get("items", []) if i.get("passed") is not None]
    if not items:
        return None
    cases = {c["id"]: c for c in load_cases("follow_up")["cases"]}
    picked = sorted(random.Random(run["run_id"]).sample(items, min(SPOT_CHECK_SIZE, len(items))), key=lambda i: i["id"])
    folder = folder or SPOT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"spotcheck_{run['run_id']}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(SPOT_COLUMNS)
        for i in picked:
            c = cases[i["id"]]
            w.writerow([i["id"], question_for(c["bank_id"], bank)["text"], case_answer(c), i["follow_up"], c["gap"],
                        "", "", ""])
    return path


def _yes_no(value: str) -> bool | None:
    v = value.strip().lower()
    return True if v in ("y", "yes", "true", "1") else False if v in ("n", "no", "false", "0") else None


def read_spotcheck(path: Path, run: dict[str, Any]) -> dict[str, Any]:
    """Your marks against the judge's. Raises ValueError for a sheet that is not filled in."""
    from app.calibration.kit import KitError, _read_rows

    try:
        rows = _read_rows(path, columns=SPOT_COLUMNS, required=["case_id", "your_targets_gap", "your_one_ask"])
    except KitError as exc:
        raise ValueError(str(exc)) from None
    judged = {i["id"]: i for i in run["parts"].get("follow_up", {}).get("items", [])}
    items, problems = [], []
    for r in rows:
        if not r["case_id"]:
            continue
        j = judged.get(r["case_id"])
        mine_gap, mine_one = _yes_no(r["your_targets_gap"]), _yes_no(r["your_one_ask"])
        if j is None or j.get("passed") is None:
            problems.append(f"{r['case_id']} is not a judged follow-up in run {run['run_id']}")
        elif mine_gap is None or mine_one is None:
            problems.append(f"{r['case_id']}: write yes or no in both your_ columns")
        else:
            items.append({"id": r["case_id"], "you_targets_gap": mine_gap, "you_one_ask": mine_one,
                          "judge_targets_gap": j["targets_gap"], "judge_one_ask": j["one_ask"], "note": r["note"]})
    if problems:
        raise ValueError("; ".join(problems))
    if not items:
        raise ValueError("no filled rows")
    agree = sum((i["you_targets_gap"] == i["judge_targets_gap"]) + (i["you_one_ask"] == i["judge_one_ask"])
                for i in items)
    return {"agreement": _pct(agree, 2 * len(items)), "marks": 2 * len(items), "agreed": agree, "items": items}


def spotcheck_run_id(path: Path) -> str:
    m = re.search(r"spotcheck_(\d{8}-\d{6})", path.name)
    if not m:
        raise ValueError("the file name must stay spotcheck_<run id>.csv")
    return m.group(1)
