"""The story bank, with a fake model, a fake embedder and a fake Supabase. Costs nothing."""

import hashlib
import json
import math
import re
import uuid

import pytest
from langchain_core.messages import AIMessage

from app import cli
from app.stories.bank import FIT_MIN, USED_MIN, StoryBank
from app.stories.embed import DIMENSIONS, Embedder, EmbedError
from app.stories.extract import extract_stories
from app.storage.sessions import delete_my_data, remote_counts
from test_storage import FakeStore as BaseStore

ME = str(uuid.uuid4())

RESUME = """RELEVANT PROFESSIONAL EXPERIENCE
Product Manager | Streamly Pvt Ltd - Jan 2024 - Present
● Launched Streamly Rooms video meetings for 4 enterprise clients, each about $25k a year
● Led a team of 12 engineers, 2 designers and 4 QA
Associate Product Manager | Fitloop Pvt Ltd - Mar 2021 - Dec 2023
● Built a wellness dashboard used by HR teams
EDUCATION
● B.E. in Information Technology, 2017
"""
# R1 Streamly Rooms, R2 team, R3 dashboard (Fitloop), R4 education


def story(title, bullets, situation="", action="", result="", metrics=(), tags=("product",), needs=()):
    return {"title": title, "source_bullets": list(bullets), "situation": situation, "action": action,
            "result": result, "metrics": list(metrics), "tags": list(tags), "needs_detail": list(needs)}


MEET = story("Streamly Rooms launch", ["R1"], situation="Enterprise clients needed video meetings inside Streamly.",
             action="Launched Streamly Rooms video meetings for enterprise clients.",
             result="Signed 4 enterprise clients, each about $25k a year.", metrics=["4 enterprise clients", "$25k a year"])
DASHBOARD = story("Fitloop dashboard", ["R3"], situation="HR teams had no view of wellness.",
                  action="Built a wellness dashboard used by HR teams.", result="")


class Chat:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def invoke(self, messages):
        self.calls.append(messages)
        reply = self.replies[min(len(self.calls) - 1, len(self.replies) - 1)]
        return AIMessage(json.dumps({"stories": reply}))


def extract(*replies):
    chat = Chat(*replies)
    stories, notes = extract_stories(RESUME, lambda: chat)
    return stories, notes, chat


# --- the extractor -----------------------------------------------------------------------------


def test_a_story_with_an_invented_number_is_retried_then_dropped():
    invented = story("Streamly Rooms growth", ["R1"], action="Launched Streamly Rooms.", result="Grew revenue by 40% in 6 months.")
    stories, notes, chat = extract([MEET, invented], [MEET, invented])
    assert len(chat.calls) == 2
    assert "number not in its cited items (40, 6)" in chat.calls[1][-1].content
    assert [s.title for s in stories] == ["Streamly Rooms launch"]
    assert any("40" in n for n in notes)


def test_the_retry_can_fix_it():
    invented = story("Streamly Rooms growth", ["R1"], action="Launched Streamly Rooms.", result="Grew revenue by 40%.")
    stories, notes, chat = extract([invented], [MEET])
    assert [s.title for s in stories] == ["Streamly Rooms launch"] and notes == []


def test_a_missing_result_goes_into_needs_detail_instead_of_being_invented():
    stories, _, _ = extract([DASHBOARD])
    s = stories[0]
    assert s.result == ""
    assert any(n.startswith("result") for n in s.needs_detail)
    assert s.job_heading.startswith("Associate Product Manager | Fitloop")


@pytest.mark.parametrize("bad,reason", [
    (story("Mixed", ["R1", "R3"], action="Launched Streamly Rooms and built a dashboard."), "mixes items from different jobs"),
    (story("Degree", ["R4"], action="Studied computer science."), "not under a job"),
    (story("Ghost", ["R9"], action="Did things."), "R9, which is not a resume item"),
    (story("Streamly Rooms partner", ["R1"], action="Launched Streamly Rooms with Zoom as a partner."), "name not in its cited items (Zoom)"),
])
def test_stories_that_break_a_rule_are_dropped(bad, reason):
    stories, notes, chat = extract([MEET, bad])
    assert [s.title for s in stories] == ["Streamly Rooms launch"]
    assert reason in chat.calls[1][-1].content


def test_numbers_from_the_job_heading_are_allowed():
    s = story("Streamly team", ["R2"], action="Led a team of 12 engineers, 2 designers and 4 QA.", result="Since 2025 at Streamly.")
    stories, notes, _ = extract([s])
    assert stories and notes == []


# --- fakes for the bank --------------------------------------------------------------------------


class FakeModel:
    """Bag of words: texts sharing words get similar vectors, like a real embedder only cruder."""

    down = False

    def embed_query(self, text):
        if FakeModel.down:
            raise ConnectionError("ollama down")
        text = re.sub(r"^search_(query|document): ", "", text)
        v = [0.0] * DIMENSIONS
        for w in re.findall(r"[a-z]{3,}", text.lower()):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % DIMENSIONS] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]


class Store(BaseStore):
    def select(self, table, user_id, *, eq=None, order=None, limit=None, columns="*"):
        rows = super().select(table, user_id, eq=eq, order=order, limit=limit)
        return [dict(r) for r in rows]

    def update(self, table, user_id, eq, values):
        self._check()
        for r in self.tables[table].values():
            if r["user_id"] == user_id and all(str(r.get(k)) == str(v) for k, v in eq.items()):
                r.update(values)

    def delete(self, table, user_id, eq):
        self._check()
        for key in [k for k, r in self.tables[table].items()
                    if r["user_id"] == user_id and all(str(r.get(k2)) == str(v) for k2, v in eq.items())]:
            del self.tables[table][key]

    def rpc(self, name, user_id, args):
        """match_stories, the same maths as the SQL function: cosine similarity, closest first."""
        self._check()
        q = json.loads(args["query_embedding"])
        out = []
        for r in self.tables["stories"].values():
            if r["user_id"] != user_id or not r.get("embedding"):
                continue
            if args.get("approved_only", True) and r["status"] != "approved":
                continue
            v = json.loads(r["embedding"])
            sim = sum(a * b for a, b in zip(q, v))
            out.append({"story_id": r["story_id"], "title": r["title"], "source_bullets": r["source_bullets"],
                        "status": r["status"], "similarity": sim})
        return sorted(out, key=lambda m: -m["similarity"])[:args["match_count"]]


@pytest.fixture(autouse=True)
def ollama_up():
    FakeModel.down = False
    yield
    FakeModel.down = False


def bank(store=None):
    return StoryBank(store or Store(), ME, Embedder(FakeModel, "fake:embedder"))


def drafts(*stories_):
    out, _, _ = extract(list(stories_))
    return out


def by_title(b, title):
    return next(s for s in b.stories() if s["title"] == title)


# --- only approved stories are searchable ----------------------------------------------------------


def test_drafts_are_never_searched_until_approved():
    b = bank()
    b.save_drafts(drafts(MEET, DASHBOARD))
    assert b.search("Tell me about launching video meetings") == []
    assert len(b.search("Tell me about launching video meetings", approved_only=False)) == 2
    b.approve(by_title(b, "Streamly Rooms launch")["story_id"])
    hits = b.search("Tell me about launching video meetings")
    assert [h["title"] for h in hits] == ["Streamly Rooms launch"] and 0 < hits[0]["similarity"] <= 1


def test_search_puts_the_closest_story_first():
    b = bank()
    b.save_drafts(drafts(MEET, DASHBOARD))
    for s in b.stories():
        b.approve(s["story_id"])
    assert b.search("a dashboard you built for HR teams")[0]["title"] == "Fitloop dashboard"
    assert b.search("launching video meetings for enterprise clients")[0]["title"] == "Streamly Rooms launch"


# --- dedupe ---------------------------------------------------------------------------------------------


def test_a_near_copy_is_flagged_for_merge_not_added_as_new():
    b = bank()
    b.save_drafts(drafts(MEET))
    counts = b.save_drafts(drafts(MEET))
    assert counts["flagged"] == 1
    first, copy = b.stories()
    assert copy["duplicate_of"] == first["story_id"] and first.get("duplicate_of") is None
    b.merge(copy["story_id"])
    assert [s["story_id"] for s in b.stories()] == [first["story_id"]]


def test_a_different_story_is_not_flagged():
    b = bank()
    b.save_drafts(drafts(MEET))
    assert b.save_drafts(drafts(DASHBOARD))["flagged"] == 0


# --- missing embeddings -----------------------------------------------------------------------------------


def test_stories_saved_while_ollama_is_down_are_embedded_later():
    b = bank()
    FakeModel.down = True
    counts = b.save_drafts(drafts(MEET, DASHBOARD))
    assert counts == {"saved": 2, "flagged": 0, "not_embedded": 2}
    assert b.embed_missing() == (0, 2)  # still down: nothing lost, nothing done
    with pytest.raises(EmbedError):
        b.search("video meetings")
    FakeModel.down = False
    assert b.embed_missing() == (2, 0)
    assert all(s["embedding_model"] == "fake:embedder" for s in b.stories())
    assert len(b.search("video meetings", approved_only=False)) == 2


# --- editing ----------------------------------------------------------------------------------------------------


def test_editing_a_field_fills_it_and_clears_it_from_needs_detail():
    b = bank()
    b.save_drafts(drafts(DASHBOARD))
    s = by_title(b, "Fitloop dashboard")
    b.edit(s["story_id"], "result", "HR teams used it every week to plan wellness sessions.")
    s = b.get(s["story_id"])
    assert s["result"].startswith("HR teams") and not any(n.startswith("result") for n in s["needs_detail"])
    with pytest.raises(ValueError):
        b.edit(s["story_id"], "status", "approved")  # approving is only ever the review choice


# --- suggestions after an interview -----------------------------------------------------------------------------


def session_values(question, answer, round_type="behavioural"):
    return {
        "setup": {"round_type": round_type},
        "plan": {"round_type": round_type, "questions": [{"bank_id": "bh-01", "bank_text": question, "position": 1}]},
        "questions": [{"question_id": "bh-01", "position": 3, "status": "answered"}],
        "transcript": [{"speaker": "candidate", "kind": "answer", "question_id": "bh-01", "text": answer}],
    }


def approved_bank():
    b = bank()
    b.save_drafts(drafts(MEET, DASHBOARD))
    for s in b.stories():
        b.approve(s["story_id"])
    return b


def test_a_clearly_better_story_is_suggested():
    b = approved_bank()
    values = session_values("Enterprise clients needed video meetings inside Streamly. How did you launch Streamly Rooms video meetings?",
                            "HR teams had no view of wellness, so I built a wellness dashboard used by HR teams.")
    [s] = b.suggestions(values)
    assert s["text"] == "For Q3, your Streamly Rooms launch story (R1) fits better than Fitloop dashboard."


def test_no_suggestion_when_the_best_story_was_used():
    b = approved_bank()
    values = session_values("Tell me about launching video meetings for enterprise clients.",
                            "I launched Streamly Rooms video meetings for enterprise clients and signed 4 of them.")
    assert b.suggestions(values) == []


def test_no_suggestions_from_drafts():
    b = bank()
    b.save_drafts(drafts(MEET, DASHBOARD))
    values = session_values("Tell me about launching video meetings.", "I built a wellness dashboard for HR teams.")
    assert b.suggestions(values) == []


# --- delete my data and the CLI ---------------------------------------------------------------------------------------


def test_delete_my_data_removes_stories(tmp_path):
    store = Store()
    store.upsert("users", [{"user_id": ME}])
    b = bank(store)
    b.save_drafts(drafts(MEET))
    assert remote_counts(store, ME)["stories"] == 1
    delete_my_data(store, ME, tmp_path, tmp_path / "sessions.sqlite")
    assert remote_counts(store, ME)["stories"] == 0


@pytest.fixture
def cli_bank(monkeypatch):
    b = bank()
    monkeypatch.setattr(cli, "_bank", lambda: b)
    return b


def test_review_edits_approves_and_deletes(cli_bank, capsys):
    cli_bank.save_drafts(drafts(DASHBOARD, MEET))
    answers = iter(["e", "result", "HR teams used it every week.", "a", "d"])
    cli.cmd_stories_review(None, read_line=lambda prompt="": next(answers))
    [s] = cli_bank.stories()
    assert s["title"] == "Fitloop dashboard" and s["status"] == "approved" and s["result"].startswith("HR teams")


def test_draft_search_is_clearly_labelled(cli_bank, capsys):
    cli_bank.save_drafts(drafts(MEET))

    class Args:
        question, k, drafts = "launching video meetings", 3, True

    cli.cmd_stories_search(Args)
    out = capsys.readouterr().out
    assert "UNAPPROVED DRAFTS" in out and "[UNAPPROVED DRAFT]" in out


# --- false alarms from the first real run (3 Dec) ---------------------------------------------------


def test_title_case_titles_and_hyphenated_words_are_not_new_names():
    s = story("Streamly Rooms Launch", ["R1"], action="Launched Streamly Rooms video meetings for enterprise clients.",
              result="Video-based meetings for 4 enterprise clients.")
    stories, notes, _ = extract([s])
    assert stories and notes == []


def test_an_invented_name_in_a_title_is_still_caught():
    s = story("Zoom Partnership Launch", ["R1"], action="Launched Streamly Rooms video meetings.")
    stories, _, chat = extract([s], [MEET])
    assert "name not in its cited items (Partnership, Zoom)" in chat.calls[1][-1].content


def test_approving_a_flagged_copy_asks_first_and_points_to_merge(cli_bank, capsys):
    cli_bank.save_drafts(drafts(MEET))
    cli_bank.approve(cli_bank.stories()[0]["story_id"])
    cli_bank.save_drafts(drafts(MEET))  # the copy, flagged
    prompts, answers = [], iter(["a", "n", "m"])

    def read_line(prompt=""):
        prompts.append(prompt)
        return next(answers)

    cli.cmd_stories_review(None, read_line=read_line)
    assert any("This looks like a copy of Streamly Rooms launch. Approve anyway?" in p for p in prompts)
    assert "Choose m to merge" in capsys.readouterr().out
    assert len(cli_bank.stories()) == 1  # merged, not approved as a second story


def test_approving_a_flagged_copy_with_y_approves_it(cli_bank):
    cli_bank.save_drafts(drafts(MEET))
    cli_bank.approve(cli_bank.stories()[0]["story_id"])
    cli_bank.save_drafts(drafts(MEET))
    answers = iter(["a", "y"])
    cli.cmd_stories_review(None, read_line=lambda prompt="": next(answers))
    assert [s["status"] for s in cli_bank.stories()] == ["approved", "approved"]


def test_answering_m_at_the_copy_prompt_merges(cli_bank):
    cli_bank.save_drafts(drafts(MEET))
    cli_bank.approve(cli_bank.stories()[0]["story_id"])
    cli_bank.save_drafts(drafts(MEET))
    answers = iter(["a", "m"])
    cli.cmd_stories_review(None, read_line=lambda prompt="": next(answers))
    assert len(cli_bank.stories()) == 1


def test_the_story_an_answer_retold_is_recorded_as_used():
    b = approved_bank()
    values = session_values("Tell me about a launch.",
                            "I launched Streamly Rooms video meetings for enterprise clients and signed 4 of them.")
    [used] = b.used_stories(values)
    assert used["title"] == "Streamly Rooms launch" and used["position"] == 3 and used["similarity"] >= USED_MIN
    assert b.used_stories(session_values("Tell me about a launch.", "I enjoy hiking on weekends.")) == []


# --- a story suggestions line, always --------------------------------------------------------------------------


def test_no_suggestion_says_why_when_no_story_fits_the_question():
    # Session 5e55a0d1: generic behavioural questions scored at most 0.56 against every story.
    b = approved_bank()
    values = session_values("Tell me about a time you failed.", "I enjoy hiking on weekends.")
    suggestions, reason = b.suggestions_with_reason(values)
    assert suggestions == [] and reason.startswith("no story fit any question well enough")
    assert f"needs {FIT_MIN:.2f}" in reason


def test_no_suggestion_says_why_when_the_used_story_was_already_best():
    b = approved_bank()
    values = session_values("Enterprise clients needed video meetings inside Streamly. How did you launch Streamly Rooms video meetings?",
                            "I launched Streamly Rooms video meetings for enterprise clients and signed 4 of them.")
    assert b.suggestions_with_reason(values) == ([], "no story was clearly better than the one you used")


@pytest.mark.parametrize("case,expected", [
    ("no stories", "you have no approved stories yet"),
    ("supabase down", "Supabase is unreachable"),
    ("ollama down", "Ollama is unreachable"),
])
def test_the_cli_always_has_a_reason_when_there_are_no_suggestions(monkeypatch, case, expected):
    store = Store()
    b = bank(store) if case == "no stories" else approved_bank()
    if case == "supabase down":
        b.store.down = True
    if case == "ollama down":
        FakeModel.down = True
    monkeypatch.setattr(cli, "_store_and_user", lambda: (b.store, ME))
    monkeypatch.setattr("app.stories.bank.StoryBank", lambda store, user_id: b)
    suggestions, used, reason = cli._story_suggestions(session_values("Tell me about a launch.", "I launched it."))
    assert suggestions == [] and reason.startswith(expected)
