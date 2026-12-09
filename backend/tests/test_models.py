"""Checks the fallback rules with fake models, so no real API calls or keys are needed."""

from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from app import models
from app.models import AllProvidersFailed, Choice, MissingKey, RoleChat


class RateLimitError(Exception):
    status_code = 429


class BadRequestError(Exception):
    status_code = 400


class Fake:
    def __init__(self, result):
        self.result = result
        self.calls = 0

    def invoke(self, messages, **kwargs):
        self.calls += 1
        if isinstance(self.result, Exception):
            raise self.result
        return AIMessage(content=self.result)


def make(role, plan):
    """plan maps a Choice to a Fake or to MissingKey."""

    def builder(choice):
        item = plan[choice]
        if item is MissingKey:
            raise MissingKey("no key")
        return item

    return RoleChat(role, list(plan), builder=builder)


A, B, C = Choice("groq", "a"), Choice("gemini", "b"), Choice("ollama", "c")


def test_first_provider_answers():
    chat = make("interviewer", {A: Fake("hi"), B: Fake("unused")})
    reply = chat.invoke("q")
    assert reply.content == "hi"
    assert chat.last_used == A
    assert reply.response_metadata["provider_used"] == "groq:a"


def test_rate_limit_falls_back_and_records_provider():
    second = Fake("from b")
    chat = make("interviewer", {A: Fake(RateLimitError("slow down")), B: second})
    assert chat.invoke("q").content == "from b"
    assert chat.last_used == B


def test_timeout_falls_back():
    chat = make("planner", {A: Fake(TimeoutError("took too long")), B: Fake("ok")})
    assert chat.invoke("q").content == "ok"


def test_missing_key_is_skipped():
    chat = make("grader", {A: MissingKey, B: Fake("ok")})
    assert chat.invoke("q").content == "ok"
    assert chat.last_used == B


def test_bad_request_stops_without_fallback():
    second = Fake("should not run")
    chat = make("grader", {A: Fake(BadRequestError("bad")), B: second})
    with pytest.raises(BadRequestError):
        chat.invoke("q")
    assert second.calls == 0


def test_all_failing_raises_clear_error():
    chat = make("interviewer", {A: Fake(RateLimitError("x")), C: Fake(TimeoutError("y"))})
    with pytest.raises(AllProvidersFailed) as err:
        chat.invoke("q")
    assert "groq:a" in str(err.value) and "ollama:c" in str(err.value)


def test_every_role_is_defined():
    assert set(models.ROLES) == {"interviewer", "planner", "triage", "grader", "second_grader", "eval_judge", "embedder", "transcriber"}


def test_no_model_names_outside_models_py():
    """Model names may only appear in app/models.py."""
    names = {c.model for c in models.all_choices()} | {models.EMBEDDER.model}
    backend = Path(__file__).resolve().parents[1]
    offenders = []
    for path in [*backend.glob("app/**/*.py"), *backend.glob("scripts/**/*.py")]:
        if path.name == "models.py" and path.parent.name == "app":
            continue
        text = path.read_text(encoding="utf-8")
        offenders += [f"{path.name}: {n}" for n in names if n in text]
    assert not offenders, offenders
