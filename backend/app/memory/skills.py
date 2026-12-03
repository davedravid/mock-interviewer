"""Skill levels from the grader's scores, and the topic tags the planner uses.

Since step 3.1 a skill level is one of the grader's five dimensions
(structure, depth, impact, own role, communication). Its level is the
average of your scores on it from the last RECENT_SESSIONS real sessions,
rounded half up. Only scores whose quote was checked word for word count;
low confidence scores and practice tests never do. Levels are rebuilt
from scratch every time, so grading a session again never counts it twice.

The planner picks questions by topic, not by dimension. Every bank
question carries topic tags from keyword rules on its rubric points
(SKILL_RULES, like "metrics" or "trade-offs"). DIMENSION_TOPICS says which
topics give practice on a weak dimension. Structure and communication
show in every answer, so they map to no topic and only appear in the
summary the planner reads.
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
MAX_EVIDENCE = 10  # (session_id, turn_id) pairs kept per dimension
MIN_SCORES_FOR_WEAK = 2  # a dimension needs this many scores before it can count as weak
WEAK_AT = 3  # level 3 or below is weak

# The grader's five dimensions, as skills.
DIMENSIONS = {
    "structure": "structure",
    "depth": "depth of insight",
    "impact": "numbers and impact",
    "ownership": "own role (I, not we)",
    "communication": "communication",
}
# Which question topics give practice on each dimension.
DIMENSION_TOPICS = {
    "impact": ["metrics", "impact"],
    "depth": ["problem_framing", "trade_offs"],
    "ownership": ["ownership", "stakeholders"],
    "structure": [],
    "communication": [],
}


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


def level(scores: list[int]) -> int:
    """The average score, rounded half up (3.5 is 4)."""
    return int(sum(scores) / len(scores) + 0.5) if scores else 1


def rebuild(sessions: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Levels from these sessions' grades (newest first, at most RECENT_SESSIONS are used).

    Each session carries "grades": rows from the grades table. Returns
    {dimension: {"level", "scores", "average", "evidence": [[session_id, turn_id], ...]}}.
    """
    out: dict[str, dict[str, Any]] = {}
    for values in sessions[:RECENT_SESSIONS]:
        for g in sorted(values.get("grades") or [], key=lambda g: g.get("turn_id") or "", reverse=True):
            if not g.get("verified") or g.get("low_confidence") or g["dimension"] not in DIMENSIONS:
                continue
            d = out.setdefault(g["dimension"], {"all": [], "evidence": []})
            d["all"].append(g["score"])
            pair = [values["session_id"], g["turn_id"]]
            if g.get("turn_id") and pair not in d["evidence"] and len(d["evidence"]) < MAX_EVIDENCE:
                d["evidence"].append(pair)
    result = {}
    for k in DIMENSIONS:
        if k in out:
            v = out[k]
            result[k] = {"level": level(v["all"]), "scores": len(v["all"]),
                         "average": round(sum(v["all"]) / len(v["all"]), 2), "evidence": v["evidence"]}
    return result


def weak_skills(levels: dict[str, dict[str, Any]], limit: int = 3) -> list[str]:
    """The weakest dimensions with enough scores, lowest level first."""
    order = list(DIMENSIONS)
    weak = [d for d, v in levels.items() if v["scores"] >= MIN_SCORES_FOR_WEAK and v["level"] <= WEAK_AT]
    # Lowest level first; on a tie, the lower average, then the most scores.
    return sorted(weak, key=lambda d: (levels[d]["level"], levels[d]["average"], -levels[d]["scores"],
                                       order.index(d)))[:limit]


def weak_topics(weak: list[str]) -> list[str]:
    """The question topics that work on these weak dimensions, no repeats."""
    return list(dict.fromkeys(t for d in weak for t in DIMENSION_TOPICS.get(d, [])))
