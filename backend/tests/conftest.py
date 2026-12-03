import os

# Tests use fake models and must never send traces to LangSmith. Until 3 Dec
# every test run sent hundreds of traces (a fake LangGraph session and the
# traced planner and brief functions), which used up the free 5,000 a month
# in one day. Four locks, so one slipping is not enough:
#   1. every tracing switch langsmith reads is "false"
#   2. no API key and an endpoint nothing listens on, so even a trace that
#      slipped through could not reach LangSmith
#   3. langsmith's own global switch is off, and its cached env values are
#      cleared (its pytest plugin loads before this file)
#   4. an autouse fixture fails any test that starts with tracing on or
#      tries to send a request to LangSmith
# This runs before .env is read, and .env never overrides a variable already set.
TRACING_SWITCHES = ("LANGSMITH_TRACING", "LANGSMITH_TRACING_V2", "LANGCHAIN_TRACING", "LANGCHAIN_TRACING_V2")
DEAD_ENDPOINT = "http://127.0.0.1:9"
for _name in TRACING_SWITCHES:
    os.environ[_name] = "false"
for _ns in ("LANGSMITH", "LANGCHAIN"):
    os.environ[f"{_ns}_API_KEY"] = ""
    os.environ[f"{_ns}_ENDPOINT"] = DEAD_ENDPOINT

import langsmith  # noqa: E402
import langsmith.utils  # noqa: E402
import pytest  # noqa: E402
import requests  # noqa: E402

langsmith.utils.get_env_var.cache_clear()
langsmith.configure(enabled=False)

from app import models  # noqa: E402


def _is_langsmith(url: str) -> bool:
    return "smith.langchain" in url or url.startswith(DEAD_ENDPOINT)


@pytest.fixture(autouse=True)
def no_langsmith(monkeypatch):
    """Fail the test if tracing is on, or if anything tries to send a request to LangSmith."""
    assert langsmith.utils.tracing_is_enabled() is False, "tracing is on inside the tests"
    sent: list[str] = []
    real_send = requests.Session.send  # every requests call, whatever adapter langsmith mounts

    def guarded_send(self, request, *args, **kwargs):
        if _is_langsmith(request.url):
            sent.append(request.url)
            raise AssertionError(f"a test tried to send to LangSmith: {request.url}")
        return real_send(self, request, *args, **kwargs)

    monkeypatch.setattr(requests.Session, "send", guarded_send)
    yield sent
    assert not sent, f"a test tried to send to LangSmith: {sent}"


@pytest.fixture(autouse=True)
def fresh_breaker_and_pacer(monkeypatch):
    """Each test starts with no remembered failures or token usage."""
    monkeypatch.setattr(models, "BREAKER", models.CircuitBreaker())
    monkeypatch.setattr(models, "PACER", models.TokenPacer())
