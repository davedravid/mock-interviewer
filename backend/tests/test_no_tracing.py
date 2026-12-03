"""Tests never send traces to LangSmith; real CLI runs still do. Costs nothing.

On 3 Dec the test suite used 4,864 of the free 5,000 traces a month: one fake
session id alone ("sess-1") had 1,650. See docs/PLAN.md, decisions.
"""

import os
import subprocess
import sys
from pathlib import Path

import langsmith
import langsmith.client
import langsmith.run_trees
import langsmith.schemas
import langsmith.utils
import pytest
import requests

from tests.conftest import DEAD_ENDPOINT, TRACING_SWITCHES

REPO = Path(__file__).resolve().parents[2]


def offline_client() -> langsmith.Client:
    """A client that already knows the server info and does not batch in the background, so it never calls out."""
    return langsmith.Client(api_url=DEAD_ENDPOINT, api_key="x", info=langsmith.schemas.LangSmithInfo(),
                            auto_batch_tracing=False)


@pytest.fixture
def spy(monkeypatch):
    """Records every place langsmith could send a trace from."""
    calls = []
    for cls, names in ((langsmith.run_trees.RunTree, ("post", "patch")),
                       (langsmith.client.Client, ("create_run", "update_run", "multipart_ingest",
                                                  "batch_ingest_runs"))):
        for name in names:
            monkeypatch.setattr(cls, name, lambda *a, _n=name, **k: calls.append(_n))
    return calls


def test_tracing_is_off_and_nothing_could_reach_langsmith_anyway():
    assert langsmith.utils.tracing_is_enabled() is False
    assert all(os.environ[n] == "false" for n in TRACING_SWITCHES)
    assert os.environ["LANGSMITH_API_KEY"] == "" and os.environ["LANGSMITH_ENDPOINT"] == DEAD_ENDPOINT


def test_the_paths_that_used_to_trace_send_nothing(spy):
    # The three names that filled the quota: "interview" (the graph), "plan_round" and "company_brief".
    from test_interview_graph import Session

    from tests.test_planner import GOOD, run

    s = Session(["vague_or_shallow", "complete"])
    for answer in ("A thin answer.", "A full answer."):
        s.say(answer)
    run(GOOD)

    @langsmith.traceable(name="company_brief")
    def traced():
        return 1

    traced()
    assert spy == []


def test_the_guard_catches_a_request_to_langsmith(no_langsmith):
    with pytest.raises(AssertionError, match="tried to send to LangSmith"):
        requests.get(f"{DEAD_ENDPOINT}/runs")
    assert no_langsmith == [f"{DEAD_ENDPOINT}/runs"]
    no_langsmith.clear()  # caught on purpose; the fixture would fail the test otherwise


def _env_file_traces() -> bool:
    env = REPO / ".env"
    if not env.exists():
        return False
    lines = dict(line.split("=", 1) for line in env.read_text(encoding="utf-8").splitlines()
                 if "=" in line and not line.lstrip().startswith("#"))
    return lines.get("LANGSMITH_TRACING", "").strip().strip('"').lower() == "true" and bool(
        lines.get("LANGSMITH_API_KEY", "").strip().strip('"'))


@pytest.mark.skipif(not _env_file_traces(), reason="no .env with LangSmith tracing turned on")
def test_a_real_cli_run_is_still_traced():
    """A fresh process that loads .env the way the CLI does has tracing on. Nothing is sent: it only checks."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LANGSMITH_", "LANGCHAIN_"))}
    code = ("from app.settings import load_settings; load_settings(); "
            "import langsmith.utils as u; print(u.tracing_is_enabled())")
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO / "backend", env=env, capture_output=True,
                         text=True, timeout=60)
    assert out.stdout.strip() == "True", out.stderr[-500:]


def test_the_spy_and_the_guard_catch_a_trace_when_tracing_is_forced_on(spy, no_langsmith):
    """Proof both checks work: the same traced call with tracing switched on is caught, and its
    request to LangSmith is stopped by the guard (it would go to a dead local port anyway)."""

    @langsmith.traceable(name="company_brief")
    def traced():
        return 1

    with langsmith.tracing_context(enabled=True, client=offline_client()):
        traced()
    langsmith.Client(api_url=DEAD_ENDPOINT, api_key="x").info  # the call that slipped past the old guard
    assert spy, "the spy missed a trace"
    assert any(u.startswith(DEAD_ENDPOINT) for u in no_langsmith), "the guard missed a request"
    no_langsmith.clear()  # caught on purpose


def test_grading_is_one_trace_with_only_the_session_id_as_input(monkeypatch):
    """When tracing is on, grading shows as one grade_session trace; its input is the session id, not the answers."""
    from app.grading import run as run_mod
    from tests.test_grading import Q3, scores, seeded, values
    from tests.test_planner import FakeChat
    from tests.test_storage import ME

    posted = []
    monkeypatch.setattr(langsmith.run_trees.RunTree, "post", lambda self, *a, **k: posted.append(self))
    monkeypatch.setattr(langsmith.run_trees.RunTree, "patch", lambda self, *a, **k: None)
    v = values()
    with langsmith.tracing_context(enabled=True, client=offline_client()):
        run_mod.grade_and_save(seeded(v), ME, v, chat_factory=lambda: FakeChat(scores(), Q3))
    roots = [r for r in posted if r.parent_run_id is None]
    assert [r.name for r in roots] == ["grade_session"]
    assert roots[0].inputs == {"session_id": v["session_id"]}
