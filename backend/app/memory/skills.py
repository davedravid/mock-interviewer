"""Skill levels, worked out by rules from your past answers.

Every rubric point in the question bank maps to one or more PM skills by
keyword rules (SKILL_RULES). A point that matches no rule is ignored.

After each answer, triage lists the rubric points the answer missed. That
gives one data point per rubric point:
- covered: the last answer on the question covered it. A "complete" answer
  covers every point; a vague or shallow one covers the points not listed
  as missing.
- missed: triage listed it as missing. An off-topic or "I do not know"
  answer, a skipped question and a timed-out question miss every point.
  A question the interviewer moved on from ("unanswered") is judged by
  its last answer, like an answered one.
- unknown, left out: a vague or shallow answer with an empty missing list,
  any other label, and questions never reached.

Levels come from the last RECENT_SESSIONS sessions only and are rebuilt
from scratch every time, so saving or syncing a session again never
counts it twice.
"""

from __future__ import annotations

import re
from typing import Any

SKILLS = {
    "user_understanding": "user understanding",
    "problem_framing": "problem framing",
    "prioritisation": "prioritisation and scope",
    "metrics": "metrics and measurement",
    "impact": "quantifying impact",
    "trade_offs": "trade-offs",
    "experimentation": "experimentation",
    "stakeholders": "stakeholders and communication",
    "ownership": "ownership",
    "strategy": "strategy",
}

# Short tags the planner sees next to each bank question, like "ps-08 [metrics, trade-offs]".
TAGS = {
    "user_understanding": "users", "problem_framing": "framing", "prioritisation": "prioritisation",
    "metrics": "metrics", "impact": "impact", "trade_offs": "trade-offs", "experimentation": "experiments",
    "stakeholders": "stakeholders", "ownership": "ownership", "strategy": "strategy",
}

# Keyword rules: a rubric point belongs to every skill whose pattern it matches.
SKILL_RULES = {
    "user_understanding": r"privacy|dignity|journey|travell|\bowner\b|\bparent|\bteacher|\bchild|\bhost\b|attendee|\bagent\b|simple to use|friction|tiring|\bfeel|\bsafe\b|\beffort|\bcomfort|\blisten|\beveryone|\bperson\b|\buser|\bcustomer|\bbuyer|\bpeople\b|\bpersona|\bneeds?\b|\bpain|frustrat|\bresearch|"
                          r"conversations|\bfeedback|\bwho\b|\bjobs? to be done|\bget done|\bstuck\b|\bconfus|"
                          r"\bexperience\b|\btrust\b|\bmotivat|\bbehaviou?r|\bfreelancer|\bclient|\bsegment|\bdriver|"
                          r"\bnew hire|\bemployee|\bstudent|\bpatient|\bseller|\bmerchant|\bcreator|\breader",
    "problem_framing": r"really comes from|truly|\broot\b|definitions|\bchallenge|what makes|\bseparates|\bpattern|reads the tickets|new information|what is different|what is shared|\bwhether\b|\broot cause|\bproblem\b|\bwhy\b|\bclarif|\bgoal|\bwhat .{0,30}\bis for\b|"
                       r"\bunderstands?\b|\bdefines?\b|\bassumption|\bsymptom|\bcauses?\b|\bunclear|\bdiagnos|"
                       r"\bbreaks? (it|the|down)|\bsituation\b|\bcontext\b|\bwhat exactly",
    "prioritisation": r"leave out|quick wins|criteria|weights|first bets|room for|\bdebt\b|dependenc|worth it|clear plan|checkpoint|simplif|light enough|minimal|realistically ship|\bkeeps? (it|the|set)|\bprioriti|\bfirst version|\bscope\b|\bmvp\b|\bfocus|\bsmallest|\bphase|\bfirst step|"
                      r"\bwhat to (change|build|cut)|\bignore\b|\bsequenc|\bdeadline|\btimeline|\bcut\b|\bsay(s|ing)? no|"
                      r"\bdecides?\b|\bpicks?\b|\bchooses?\b|\bmust.have|\blater path|\broadmap",
    "metrics": r"\bcompar|\bfair|before and after|splits? by|significant|opt.outs|uninstall|\bchurn|adoption|quality|resolution|\bsample|renew|regret|time zones|filters|negative effect|\bmeasur|\bmetric|\btrack|\bkpis?\b|\bsuccess\b|\bdata\b|\bdistribution|\baverage|\brates?\b|"
               r"\bdashboard|\bnumbers?\b|\bfunnel|\bretention|\bconversion|\bbaseline|\bsignal|\banalytics|"
               r"\bhow (they|to) (would )?know|\bworked\b|\busage\b|\bsegment",
    "impact": r"got better|turned out|what changed|changed afterwards|effect on|\bresults?\b|\bimpact|\brevenue|\boutcomes?\b|\bnumbers where possible|\bcost|\bsav(e|ing)s?\b|"
              r"\bvalue\b|\bprogress\b|\bgains?\b|\bprofit|\bmoney\b|\bmade a difference",
    "trade_offs": r"\bwrong\b|made.up|worst case|fallback|switch back|wind it down|pull back|\bserved both|privacy|safety|trade.?offs?|\bweighs?\b|\boptions\b|\brisks?\b|\bbalanc|\bversus\b|\bdownside|"
                  r"\bconditions\b|\bcosts?\b|\bwithout (hurting|breaking|losing)|\bhurt|\bharm|\bprotect|"
                  r"\bboth sides|\bput off|\bcompromis|\bconstraint|\bweakness",
    "experimentation": r"gradually|switch back|\bappl(y|ied)\b|\btests?\b|\btesting\b|\bexperiment|\ba/b\b|\bpilot|\bsmall group|\biterat|\badjust|"
                       r"\bprototyp|\bvalidat|\bway back|\broll ?back|\brollout|\bstages?\b|\bhypothes|\btrial",
    "stakeholders": r"\bceo\b|presented|landed|conversation|points of view|respond|written update|meetings|check.in|rhythm|operator|investor|explained|respectful|\bhelp\b|employer|sounds|clear order|two minutes|\bstakeholder|\bteams?\b|\bcommunicat|\balign|\blegal\b|\bengineer|\bsales\b|\bsupport\b|"
                    r"\bescalat|\brelationship|\bagree|\binvolv|\bmanager|\bleadership|\bexecutive|\bpartners?\b|"
                    r"\bdesign(er)?s?\b|\bconcerns|\bpersua|\binfluenc|\bclose(s)? the loop|\bhr\b|\bdisagree|"
                    r"\bconflict|\bblam|\btells?\b|\bexplains? (the|their|why|how)",
    "ownership": r"\bacted\b|quickly|how fast|did to|beyond|hard moment|patience|consistenc|lesson|happen(ing)? again|\bprocess\b|concrete actions|carried out|\btheir own\b|\bown (role|part)|\bownership|\bresponsib|\blearn(ed|t)?\b|\bdifferently|"
                 r"\bdecision they made|\baccountab|\bmistake|\bfail|\bstep(ped)? up|\binitiative|\bdrove\b|"
                 r"\bactions? (they )?took|\btook\b|\bpersonal|\bhonest|\breflect",
    "strategy": r"\bcore\b|\bwin\b|niche|funding|\bcash\b|attract|buying|partnering|first side|countr|this company|role offers|this role|transition|upgrades|\bstrateg|\bmarket|\bcompetit|\bstrengths|\blong.term|\bgrowth|\bgrow\b|\bbusiness model|"
                r"\bpricing|\bpaid\b|\bplan\b.{0,20}\bpaid|\bposition|\bdifferentiat|\becosystem|\bplatform|"
                r"\bmoat|\bpartnership|\bexpan|\bopportunit|\brecommend|\bstickiness|\bvision|\bmonetis|"
                r"\bbuild.{0,10}buy|\bspeed to market|\bcapital|\bregulat|\bcompany'?s\b",
}
_COMPILED = {s: re.compile(p, re.IGNORECASE) for s, p in SKILL_RULES.items()}

RECENT_SESSIONS = 10  # levels come from this many recent sessions
MAX_EVIDENCE = 10  # (session_id, turn_id) pairs kept per skill
MIN_POINTS_FOR_WEAK = 2  # a skill needs this many data points before it can count as weak
WEAK_AT = 3  # level 3 or below is weak

ALL_MISSED_LABELS = ("off_topic", "dont_know")
ALL_MISSED_STATUSES = ("skipped", "timed_out")
# "unanswered" is a question the interviewer moved on from after non-answers
# (like "I do not know" twice), so its last answer is still judged.
JUDGED_STATUSES = ("answered", "unanswered")


def skills_for_point(point: str) -> list[str]:
    """The skills one rubric point tests, in SKILLS order. Empty when no rule matches."""
    return [s for s in SKILLS if _COMPILED[s].search(point)]


def question_skills(rubric: list[str], limit: int = 3) -> list[str]:
    """The skills a question tests most: the ones the most rubric points map to."""
    count: dict[str, int] = {}
    for p in rubric:
        for s in skills_for_point(p):
            count[s] = count.get(s, 0) + 1
    order = list(SKILLS)
    return sorted(count, key=lambda s: (-count[s], order.index(s)))[:limit]


def _last_answer(transcript: list[dict[str, Any]], question_id: str) -> dict[str, Any] | None:
    answers = [t for t in transcript if t["speaker"] == "candidate" and t.get("question_id") == question_id
               and t.get("triage")]
    return answers[-1] if answers else None


def _last_turn(transcript: list[dict[str, Any]], question_id: str) -> dict[str, Any] | None:
    turns = [t for t in transcript if t.get("question_id") == question_id]
    return turns[-1] if turns else None


def point_results(values: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per rubric point with a known result: skill, shown (covered) or not, and the turn it came from."""
    plan = values.get("plan") or {}
    rubrics = {q["bank_id"]: q.get("rubric") or [] for q in plan.get("questions", [])}
    transcript = values.get("transcript") or []
    out = []
    for record in values.get("questions") or []:
        qid, status = record["question_id"], record["status"]
        rubric = rubrics.get(qid, [])
        answer = _last_answer(transcript, qid)
        if status in ALL_MISSED_STATUSES:
            missed, turn = set(rubric), answer or _last_turn(transcript, qid)
        elif status in JUDGED_STATUSES and answer:
            t = answer["triage"]
            if t["label"] == "complete":
                missed = set()
            elif t["label"] in ALL_MISSED_LABELS:
                missed = set(rubric)
            elif t["label"] == "vague_or_shallow" and t.get("missing"):
                missed = set(t["missing"]) & set(rubric)
            else:
                continue  # unknown: no clear signal
            turn = answer
        else:
            continue  # not reached, or no answer to judge
        if turn is None:
            continue
        for point in rubric:
            for skill in skills_for_point(point):
                out.append({"skill": skill, "shown": point not in missed, "session_id": values["session_id"],
                            "turn_id": turn["turn_id"], "at": turn.get("timestamp") or ""})
    return out


def level(shown: int, total: int) -> int:
    """1 to 5: 1 + 4 x the share of points shown, rounded."""
    return 1 + round(4 * shown / total) if total else 1


def rebuild(sessions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Skill levels from these sessions (newest first, at most RECENT_SESSIONS are used).

    Returns {skill: {"level", "shown", "points", "evidence": [[session_id, turn_id], ...]}}.
    """
    rows = [r for values in sessions[:RECENT_SESSIONS] for r in point_results(values)]
    rows.sort(key=lambda r: r["at"], reverse=True)
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        s = out.setdefault(r["skill"], {"shown": 0, "points": 0, "evidence": []})
        s["points"] += 1
        s["shown"] += r["shown"]
        pair = [r["session_id"], r["turn_id"]]
        if pair not in s["evidence"] and len(s["evidence"]) < MAX_EVIDENCE:
            s["evidence"].append(pair)
    for s in out.values():
        s["level"] = level(s["shown"], s["points"])
    return {k: out[k] for k in SKILLS if k in out}


def weak_skills(levels: dict[str, dict[str, Any]], limit: int = 3) -> list[str]:
    """The weakest skills with enough data, lowest level first."""
    order = list(SKILLS)
    weak = [s for s, v in levels.items() if v["points"] >= MIN_POINTS_FOR_WEAK and v["level"] <= WEAK_AT]
    # Lowest level first; on a tie, the lower share shown, then the most evidence.
    return sorted(weak, key=lambda s: (levels[s]["level"], levels[s]["shown"] / levels[s]["points"],
                                       -levels[s]["points"], order.index(s)))[:limit]
