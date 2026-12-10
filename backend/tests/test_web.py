"""Phase 4: the voice page's server side, over a real WebSocket with fake models. Costs nothing.

The browser parts (speech, silence rules, barge-in) are tested in tests/js (turn.test.js, personas.test.js, audio.test.js),
run by test_turn_rules_in_node below.
"""

import base64
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

from app import cli, models
from app.interview.graph import Deps, build_graph
from app.interview.triage import TOO_LONG_WORDS
from app.main import app
from app.web import routes, session as web_session, timing
from app.web.session import WebInterview
from tests.test_interview_graph import PLANNER_REPLY, Chat, label

FORM = {"name": "Sam Rivera", "company": "Acme", "role": "Product Manager", "round": "product_sense",
        "seniority": "PM", "minutes": 30}


class FakeSaver:
    def __init__(self, synced=True):
        self.saves, self.synced = [], synced

    def save(self, values, *, final=False):
        self.saves.append((len(values.get("transcript", [])), final))
        return Path("local.json"), self.synced


DEBRIEF = {"summary": "Clear answers, thin on numbers.",
           "strengths": [{"position": 1, "dimension": "structure", "score": 4, "reason": "Clear order.",
                          "quote": "First I would", "turn_id": "t004"}],
           "fixes": [{"position": 2, "dimension": "impact", "score": 2, "reason": "No numbers.", "quote": None}],
           "weakest": {"position": 2, "average": 2.4, "bank_text": "Tell me about a launch.", "story_why": "no story fits"},
           "suggestions_line": "No new stories.", "graded_by": "fake", "graded_at": "2026-12-09T10:00:00"}
GRADES = {"questions": [{"position": 1, "question_id": "bh-01", "status": "graded",
                         "scores": {"structure": {"score": 4}, "impact": {"score": 3}}}]}


class World:
    """One fake world shared by every connection, so a session can be continued."""

    def __init__(self):
        self.checkpointer = InMemorySaver()
        self.triage = Chat(fn=lambda m: label("complete"))
        self.interviewer = Chat(fn=lambda m: "What was the result, in numbers?")
        self.saver = FakeSaver()
        self.finished = []
        self.say_calls = []

    def interview(self):
        deps = Deps(triage_chat=lambda: self.triage, interviewer_chat=lambda: self.interviewer,
                    planner_chat=lambda: Chat([PLANNER_REPLY]))
        graph = build_graph(deps, self.checkpointer)

        def brief_for(setup, args, say):
            say("Research skipped in the test.")
            return None

        def finish(values, saver, say, on_graded=None):
            self.finished.append(values["session_id"])
            if on_graded:
                on_graded(DEBRIEF, GRADES)
            say("Session summary for the test.")
            say("Debrief for the test.")
            return True

        return WebInterview(graph=graph, saver=self.saver, brief_for=brief_for,
                            load_memory=lambda setup, say: None, finish=finish)


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = World()
    monkeypatch.setattr(routes, "make_interview", w.interview)
    monkeypatch.setattr(timing, "TIMING_DIR", tmp_path / "timings")
    monkeypatch.setattr(web_session, "UPLOAD_DIR", tmp_path / "uploads")
    return w


def until(ws, kind):
    """Messages up to and including the first of this type."""
    got = []
    while True:
        m = ws.receive_json()
        got.append(m)
        if m["type"] == kind:
            return got


def start(ws, form=None):
    ws.send_json({"type": "start", "form": form or FORM})
    return until(ws, "your_turn")


# --- the page -----------------------------------------------------------------------------------


def test_the_page_and_its_scripts_are_served():
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200 and "/static/app.js" in page.text and "/static/turn.js" in page.text
    for name in ("app.js", "turn.js", "personas.js", "audio.js", "recorder-worklet.js", "style.css"):
        assert client.get(f"/static/{name}").status_code == 200
    assert client.get("/health").json() == {"status": "ok", "phase": 4}


# --- a whole session ----------------------------------------------------------------------------


def test_a_whole_session_runs_the_graph_like_the_cli_and_ends_with_the_debrief(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        first = start(ws)
        kinds = [m["type"] for m in first]
        assert kinds[0] == "status" and "plan" in kinds and kinds[-1] == "your_turn"
        assert any("Research skipped in the test." in m.get("text", "") for m in first)
        turns = [m for m in first if m["type"] == "turn"]
        assert [t["kind"] for t in turns] == ["intro", "ask"]
        assert first[-1]["kind"] == "answer"
        plan = next(m for m in first if m["type"] == "plan")
        session_id = plan["session_id"]
        assert plan["questions"] >= 1 and plan["company"] and plan["length_minutes"]
        assert first[-1]["question"] == 1 and first[-1]["of"] == plan["questions"]

        for n in range(12):  # each complete answer gets one pushback, so two answers a question
            ws.send_json({"type": "answer", "text": f"Answer {n} with a user, a metric and a trade-off."})
            got = until(ws, "your_turn")
            mine = [m for m in got if m["type"] == "turn" and m["speaker"] == "candidate"]
            assert mine[0]["text"] == f"Answer {n} with a user, a metric and a trade-off."
            assert all("server_ms" in m for m in got)
            ws.send_json({"type": "timing", "wait": 1500, "to_text": 5, "reply": 900 + n, "to_audio": 200,
                          "total": 2600, "server": 850, "turn_id": "t", "mode": "speech"})
            assert ws.receive_json()["type"] == "timing_saved"
        assert got[-1]["kind"] == "closing"

        ws.send_json({"type": "answer", "text": "No questions, thank you."})
        end = until(ws, "timing_summary")
        types = [m["type"] for m in end]
        assert "finished" in types and "debrief" in types
        debrief = next(m for m in end if m["type"] == "debrief")
        assert debrief["text"] == "Session summary for the test.\nDebrief for the test." and debrief["graded"]
        summary = end[-1]
        assert summary["summary"]["reply"]["median"] == 905 and summary["summary"]["total"]["turns"] == 12
        assert any("you stop to first sound" in line for line in summary["lines"])
    assert world.finished == [session_id]
    # saved after every answer, like the CLI
    assert len(world.saver.saves) >= 13


def test_a_long_typed_answer_arrives_whole(world):
    long_answer = " ".join(f"word{i}" for i in range(TOO_LONG_WORDS + 400))
    with TestClient(app).websocket_connect("/ws") as ws:
        start(ws)
        ws.send_json({"type": "answer", "text": long_answer})
        got = until(ws, "your_turn")
    mine = next(m for m in got if m["type"] == "turn" and m["speaker"] == "candidate")
    assert mine["text"] == long_answer  # not cut
    # the graph treats it the way it treats any long answer: "let me stop you there"
    assert any(m["type"] == "turn" and m["text"].startswith("Sorry to cut in") for m in got)


def test_a_bad_setup_is_refused_with_the_reason(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "start", "form": {**FORM, "round": "karaoke", "minutes": 5}})
        msgs = until(ws, "error")
    assert "round_type" in msgs[-1]["text"] and "length_minutes" in msgs[-1]["text"]


def test_a_resume_upload_is_read_then_deleted(world, tmp_path):
    resume = "Led the launch of Streamly Rooms for 4 enterprise clients."
    form = {**FORM, "round": "experience",
            "resume": {"name": "cv.txt", "data": base64.b64encode(resume.encode()).decode()}}
    interview = world.interview()
    seen = {}
    real = interview.graph.invoke

    def spy(state, config):
        if isinstance(state, dict) and "setup" in state:
            seen["resume"] = state["setup"]["resume_text"]
        return real(state, config)

    interview.graph.invoke = spy
    interview.start(form)
    assert seen["resume"] == resume
    assert list((tmp_path / "uploads").glob("*")) == []


def test_a_resume_of_the_wrong_type_is_refused(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "start", "form": {**FORM, "resume": {"name": "cv.exe", "data": "AAAA"}}})
        msgs = until(ws, "error")
    assert ".pdf" in msgs[-1]["text"]


# --- stop and continue ---------------------------------------------------------------------------


def test_stop_saves_and_the_session_can_be_continued_from_another_page(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        first = start(ws)
        session_id = next(m for m in first if m["type"] == "plan")["session_id"]
        ws.send_json({"type": "answer", "text": "My first answer."})
        until(ws, "your_turn")
        ws.send_json({"type": "stop"})
        stopped = ws.receive_json()
    assert stopped == {"type": "stopped", "session_id": session_id, "synced": True}
    assert world.saver.saves[-1][1] is True  # a final save

    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "resume", "session_id": session_id})
        again = until(ws, "your_turn")
    assert [m["type"] for m in again if m["type"] == "turn"] == ["turn"] * 3  # the last few turns
    assert again[-1]["kind"] == "answer"


def test_end_stops_the_interview_now_and_grades_what_was_answered(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        first = start(ws)
        session_id = next(m for m in first if m["type"] == "plan")["session_id"]
        ws.send_json({"type": "answer", "text": "My first answer."})
        until(ws, "your_turn")
        ws.send_json({"type": "end"})
        got = until(ws, "debrief")
    goodbye = [m for m in got if m["type"] == "turn"]
    assert goodbye[-1]["kind"] == "end" and goodbye[-1]["speaker"] == "interviewer"
    assert any(m["type"] == "finished" for m in got)
    assert got[-1]["report"]["summary"] == DEBRIEF["summary"]
    assert world.finished == [session_id]


def test_end_before_a_session_says_so(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "end"})
        assert ws.receive_json() == {"type": "error", "text": "The interview is not running."}


def test_continuing_an_unknown_session_says_so(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "resume", "session_id": "no-such-session"})
        assert "No saved session" in ws.receive_json()["text"]


def test_one_page_runs_one_session(world):
    with TestClient(app).websocket_connect("/ws") as ws:
        start(ws)
        ws.send_json({"type": "start", "form": FORM})
        assert "already has a session" in ws.receive_json()["text"]


# --- Whisper fallback ------------------------------------------------------------------------------


def test_recorded_audio_goes_to_whisper_and_comes_back_as_text(world, monkeypatch):
    sent = {}

    def fake(audio, filename, prompt=""):
        sent.update(audio=audio, filename=filename, prompt=prompt)
        return "I would start with the users."

    monkeypatch.setattr(routes, "transcribe_fn", lambda: fake)
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "transcribe", "audio": base64.b64encode(b"wav bytes").decode(), "mime": "audio/wav",
                      "browser_text": "I would start with the users", "voiced_ms": 2500})
        assert ws.receive_json() == {"type": "transcript", "text": "I would start with the users.", "source": "whisper"}
    assert sent["audio"] == b"wav bytes" and sent["filename"] == "answer.wav"


def test_a_silent_recording_never_reaches_whisper(world, monkeypatch):
    def never(*a, **k):
        raise AssertionError("Whisper was called on silence")

    monkeypatch.setattr(routes, "transcribe_fn", lambda: never)
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "transcribe", "audio": base64.b64encode(b"x").decode(), "mime": "audio/wav",
                      "browser_text": "", "voiced_ms": 120})
        got = ws.receive_json()
    assert got["text"] == "" and got["source"] == "none" and got["fallback"] == "silence"


def test_invented_whisper_text_falls_back_to_the_browser_text(world, monkeypatch):
    monkeypatch.setattr(routes, "transcribe_fn", lambda: (lambda *a, **k: "Thank you for watching."))
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "transcribe", "audio": base64.b64encode(b"x").decode(), "mime": "audio/wav",
                      "browser_text": "we cut scope to ship on time", "voiced_ms": 3000})
        got = ws.receive_json()
    assert got["text"] == "we cut scope to ship on time" and got["source"] == "browser"
    assert got["fallback"] == "invented" and "invented" in got["reason"]


def test_a_whisper_limit_falls_back_to_the_browser_text_and_says_why(world, monkeypatch):
    def limited(*a, **k):
        raise models.TranscribeError("groq:whisper answered 429")

    monkeypatch.setattr(routes, "transcribe_fn", lambda: limited)
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "transcribe", "audio": base64.b64encode(b"x").decode(), "mime": "audio/wav",
                      "browser_text": "I led the pricing change", "voiced_ms": 3000})
        got = ws.receive_json()
    assert got["text"] == "I led the pricing change" and got["fallback"] == "limit"


def test_a_whisper_failure_with_no_browser_text_switches_the_page_to_typing(world, monkeypatch):
    def broken(*a, **k):
        raise models.TranscribeError("groq:whisper answered 503")

    monkeypatch.setattr(routes, "transcribe_fn", lambda: broken)
    with TestClient(app).websocket_connect("/ws") as ws:
        ws.send_json({"type": "transcribe", "audio": base64.b64encode(b"x").decode(), "mime": "audio/webm",
                      "voiced_ms": 3000})
        got = ws.receive_json()
    assert got["type"] == "transcribe_failed" and got["reason"] == "Whisper failed"


class FakeHttp:
    def __init__(self, status=200, body=None):
        self.status, self.body, self.calls = status, body or {"text": " hello there "}, []

    def post(self, url, **kw):
        self.calls.append((url, kw))
        return type("R", (), {"status_code": self.status, "json": lambda _self: self.body})()


def test_transcribe_sends_the_whisper_model_from_models_py(monkeypatch):
    monkeypatch.setattr(models, "env", lambda name, default="": "test-key" if name == "GROQ_API_KEY" else default)
    http = FakeHttp()
    assert models.transcribe(b"audio", "answer.webm", client=http) == "hello there"
    url, kw = http.calls[0]
    assert url == models.GROQ_TRANSCRIBE_URL
    assert kw["data"]["model"] == models.GROQ_WHISPER and kw["data"]["language"] == "en"
    assert kw["files"]["file"] == ("answer.webm", b"audio")
    with pytest.raises(models.TranscribeError, match="503"):
        models.transcribe(b"audio", client=FakeHttp(status=503))
    with pytest.raises(models.TranscribeError, match="no audio"):
        models.transcribe(b"", client=FakeHttp())


# --- timing ------------------------------------------------------------------------------------------


def test_timing_keeps_only_known_gaps_and_summarises_median_and_p90(tmp_path):
    row = timing.record("s1", {"reply": 1200.4, "total": -5, "wait": "x", "evil": 1, "to_audio": float("nan"),
                               "mode": "speech"}, folder=tmp_path)
    assert row == {"reply": 1200, "mode": "speech"}
    for v in (100, 200, 300, 400, 500, 600, 700, 800, 900, 1000):
        timing.record("s2", {"reply": v}, folder=tmp_path)
    s = timing.summary(timing.load("s2", folder=tmp_path))
    assert s["reply"] == {"turns": 10, "median": 500, "p90": 900}


def test_timing_keeps_where_the_text_came_from_and_counts_the_fallbacks(tmp_path):
    row = timing.record("s3", {"reply": 900, "source": "browser", "fallback": "limit", "detail": "x"}, folder=tmp_path)
    assert row == {"reply": 900, "source": "browser", "fallback": "limit"}
    assert timing.clean({"source": "evil", "fallback": "evil"}) == {}
    timing.record("s3", {"reply": 800, "source": "whisper"}, folder=tmp_path)
    lines = timing.summary_lines(timing.load("s3", folder=tmp_path))
    assert lines[-1] == "  Whisper text used for 1 of 2 spoken answers (browser text for the rest: 1 limit)"


# --- the shared ending ------------------------------------------------------------------------------


def test_finish_session_writes_through_say_not_print(capsys, monkeypatch):
    lines = []
    values = {"session_id": "s-1", "setup": {"company": "Acme"}, "transcript": [], "questions": [], "plan": None,
              "status": "done"}
    monkeypatch.setattr(cli, "_story_suggestions", lambda v: ([], [], "none"))
    monkeypatch.setattr("app.interview.transcript.format_summary", lambda v, p: "SUMMARY")
    graded = cli.finish_session(values, FakeSaver(synced=False), say=lambda *a: lines.append(" ".join(map(str, a))))
    assert graded is False
    assert "SUMMARY" in lines and any("Grading waits" in line for line in lines)
    assert capsys.readouterr().out == ""


# --- the browser rules, in Node ----------------------------------------------------------------------


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_turn_rules_and_personas_in_node():
    folder = Path(__file__).resolve().parent / "js"
    tests = [str(folder / "turn.test.js"), str(folder / "personas.test.js"), str(folder / "audio.test.js")]
    r = subprocess.run(["node", "--test", *tests], capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
