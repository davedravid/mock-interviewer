"""Short waits, the token pacer, the circuit breaker and plain error reasons.

Everything uses fake models and a fake clock, so nothing really waits.
"""

import pytest
from langchain_core.messages import AIMessage

from app.models import (
    AllProvidersFailed,
    Choice,
    CircuitBreaker,
    RoleChat,
    TokenPacer,
    build_chat_model,
    describe_error,
    retry_after,
)

A, B = Choice("groq", "a"), Choice("gemini", "b")


class RateLimitError(Exception):
    status_code = 429


class ServiceUnavailable(Exception):
    status_code = 503


class BadRequestError(Exception):
    status_code = 400


def tpm_error(seconds="5.55s"):
    return RateLimitError(
        "Error code: 429 - Rate limit reached for model `openai/gpt-oss-120b` on tokens per minute (TPM): "
        f"Limit 8000, Used 4119, Requested 4621. Please try again in {seconds}."
    )


class Script:
    """A fake model that plays back results in order (exceptions are raised)."""

    def __init__(self, *results, usage=None):
        self.results = list(results)
        self.calls = 0
        self.usage = usage

    def invoke(self, messages, **kwargs):
        item = self.results[min(self.calls, len(self.results) - 1)]
        self.calls += 1
        if isinstance(item, Exception):
            raise item
        return AIMessage(content=item, usage_metadata=self.usage) if self.usage else AIMessage(content=item)


class Clock:
    def __init__(self, t=1_000_000.0):
        self.t = t
        self.slept = []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.slept.append(s)
        self.t += s


def chat(plan, clock=None, breaker=None, pacer=None, role="interviewer"):
    clock = clock or Clock()
    return RoleChat(role, list(plan), builder=lambda c: plan[c], clock=clock, sleep=clock.sleep,
                    breaker=breaker or CircuitBreaker(), pacer=pacer or TokenPacer(limits={}))


# --- reading errors -----------------------------------------------------------


@pytest.mark.parametrize("text,seconds", [
    ("Please try again in 5.55s.", 5.55),
    ("Please try again in 750ms.", 0.75),
    ("Please try again in 1m2.5s.", 62.5),
])
def test_retry_after_is_read_from_the_message(text, seconds):
    assert retry_after(RateLimitError(text)) == pytest.approx(seconds)


def test_no_retry_hint_means_none():
    assert retry_after(RateLimitError("slow down")) is None


@pytest.mark.parametrize("exc,reason", [
    (tpm_error(), "tokens-per-minute limit"),
    (RateLimitError("Rate limit reached on requests per minute (RPM)"), "requests-per-minute limit"),
    (RateLimitError("429 Provider returned error"), "rate limit"),
    (ServiceUnavailable("503 UNAVAILABLE. This model is currently experiencing high demand"), "busy (503)"),
    (TimeoutError("took too long"), "timed out"),
])
def test_errors_are_described_plainly(exc, reason):
    assert describe_error(exc) == reason


# --- short waits ---------------------------------------------------------------


def test_short_rate_limit_wait_retries_the_same_model_once():
    clock = Clock()
    groq = Script(tpm_error("5.55s"), "answer")
    breaker = CircuitBreaker()
    c = chat({A: groq, B: Script("from gemini")}, clock=clock, breaker=breaker)
    assert c.invoke("q").content == "answer"
    assert c.last_used == A
    assert clock.slept == [pytest.approx(5.55)]
    assert breaker._state.get(A.label()) is None  # the short wait did not count


def test_long_rate_limit_wait_falls_back_at_once():
    clock = Clock()
    c = chat({A: Script(tpm_error("30s")), B: Script("from gemini")}, clock=clock)
    assert c.invoke("q").content == "from gemini"
    assert clock.slept == []


def test_short_wait_then_second_failure_falls_back_and_counts_once():
    breaker = CircuitBreaker()
    c = chat({A: Script(tpm_error("2s"), tpm_error("2s")), B: Script("ok")}, breaker=breaker)
    assert c.invoke("q").content == "ok"
    assert breaker._state[A.label()].failures == 1


def test_failure_reasons_are_plain():
    c = chat({A: Script(tpm_error("30s")), B: Script(ServiceUnavailable("503 high demand"))})
    with pytest.raises(AllProvidersFailed) as err:
        c.invoke("q")
    assert err.value.reasons == ["groq:a: tokens-per-minute limit", "gemini:b: busy (503)"]


class LengthFinishReasonError(Exception):
    """Same name as the error LangChain raises when JSON output is cut off."""


def test_cut_off_reply_moves_to_the_next_model_without_counting():
    breaker = CircuitBreaker()
    c = chat({A: Script(LengthFinishReasonError("Could not parse response content as the length limit was reached")),
              B: Script("from b")}, breaker=breaker)
    assert c.invoke("q").content == "from b"
    assert breaker._state.get(A.label()) is None


def test_cut_off_is_described_plainly():
    assert describe_error(LengthFinishReasonError("x")) == "reply cut off by the length limit"


# --- circuit breaker ---------------------------------------------------------


def test_breaker_opens_after_three_failures_and_skips():
    clock = Clock()
    breaker = CircuitBreaker()
    flaky = Script(ServiceUnavailable("503"))
    backup = Script("backup")
    for _ in range(3):
        chat({A: flaky, B: backup}, clock=clock, breaker=breaker).invoke("q")
    assert flaky.calls == 3
    c = chat({A: flaky, B: backup}, clock=clock, breaker=breaker)
    assert c.invoke("q").content == "backup"
    assert flaky.calls == 3  # skipped this time


def test_breaker_tracks_each_model_separately():
    clock, breaker = Clock(), CircuitBreaker()
    other = Choice("groq", "other-model")
    for _ in range(3):
        chat({A: Script(ServiceUnavailable("503")), B: Script("x")}, clock=clock, breaker=breaker).invoke("q")
    assert breaker.open_until(A.label(), clock()) is not None
    assert breaker.open_until(other.label(), clock()) is None


def test_breaker_gives_one_trial_after_ten_minutes():
    clock, breaker = Clock(), CircuitBreaker()
    flaky = Script(ServiceUnavailable("503"), ServiceUnavailable("503"), ServiceUnavailable("503"), "recovered")
    for _ in range(3):
        chat({A: flaky, B: Script("x")}, clock=clock, breaker=breaker).invoke("q")
    clock.t += 601
    c = chat({A: flaky, B: Script("x")}, clock=clock, breaker=breaker)
    assert c.invoke("q").content == "recovered"
    assert breaker.open_until(A.label(), clock()) is None  # success reset it


def test_failed_trial_reopens_for_another_ten_minutes():
    clock, breaker = Clock(), CircuitBreaker()
    flaky = Script(ServiceUnavailable("503"))
    for _ in range(3):
        chat({A: flaky, B: Script("x")}, clock=clock, breaker=breaker).invoke("q")
    clock.t += 601
    chat({A: flaky, B: Script("x")}, clock=clock, breaker=breaker).invoke("q")
    assert flaky.calls == 4
    assert breaker.open_until(A.label(), clock()) == pytest.approx(clock() + 600)


def test_permanent_errors_do_not_count_toward_the_breaker():
    breaker = CircuitBreaker()
    for _ in range(3):
        with pytest.raises(BadRequestError):
            chat({A: Script(BadRequestError("bad")), B: Script("x")}, breaker=breaker).invoke("q")
    assert breaker.open_until(A.label(), 0) is None


def test_all_skipped_says_when_they_come_back():
    clock, breaker = Clock(), CircuitBreaker()
    for _ in range(3):
        with pytest.raises(AllProvidersFailed):
            chat({A: Script(ServiceUnavailable("503"))}, clock=clock, breaker=breaker).invoke("q")
    with pytest.raises(AllProvidersFailed) as err:
        chat({A: Script("never")}, clock=clock, breaker=breaker).invoke("q")
    assert "skipped after 3 failures in a row (back at" in str(err.value)


# --- token pacer -------------------------------------------------------------


def test_pacer_waits_when_the_minute_budget_is_nearly_used():
    clock = Clock()
    pacer = TokenPacer(limits={A.label(): 8000})
    pacer.record(A.label(), 7000, clock() - 50)  # used 50 seconds ago
    c = chat({A: Script("ok")}, clock=clock, pacer=pacer)
    c.invoke("x" * 2000)  # about 500 tokens plus the reply allowance
    assert clock.slept == [pytest.approx(10)]  # waits until the old usage rolls off


def test_pacer_moves_on_when_the_wait_would_be_too_long():
    clock = Clock()
    pacer = TokenPacer(limits={A.label(): 8000})
    pacer.record(A.label(), 7900, clock() - 5)  # would need 55 seconds
    c = chat({A: Script("unused"), B: Script("from b")}, clock=clock, pacer=pacer)
    assert c.invoke("q").content == "from b"
    assert clock.slept == []


def test_pacer_tracks_each_model_separately():
    pacer = TokenPacer(limits={A.label(): 8000})
    pacer.record(A.label(), 8000, 0)
    assert pacer.wait_needed(A.label(), 100, 1) > 0
    assert pacer.wait_needed("groq:other-model", 100, 1) == 0


def test_pacer_records_real_usage_from_the_reply():
    clock = Clock()
    pacer = TokenPacer(limits={A.label(): 8000})
    usage = {"input_tokens": 2000, "output_tokens": 500, "total_tokens": 2500}
    chat({A: Script("ok", usage=usage)}, clock=clock, pacer=pacer).invoke("q")
    assert sum(t for _, t in pacer._used[A.label()]) == 2500


def test_default_pacer_knows_the_groq_limit():
    assert TokenPacer().limits["groq:openai/gpt-oss-120b"] == 8000


def test_planner_uses_its_own_groq_model_with_its_own_budget():
    from app import models
    planner = models.CHAT_ROLES["planner"]
    assert [c.provider for c in planner] == ["gemini", "groq", "openrouter", "ollama"]
    groq = planner[1]
    assert groq.model != models.GROQ_GPT_OSS  # does not eat the interviewer's budget
    assert TokenPacer().limits[groq.label()] == 8000
    pacer = TokenPacer()
    pacer.record(f"groq:{models.GROQ_GPT_OSS}", 8000, 0)
    assert pacer.wait_needed(groq.label(), 2000, 1) == 0


# --- JSON mode reaches each provider ------------------------------------------


@pytest.mark.parametrize("provider,check", [
    ("groq", lambda m: m.model_kwargs.get("response_format") == {"type": "json_object"}),
    ("openrouter", lambda m: m.model_kwargs.get("response_format") == {"type": "json_object"}),
    ("gemini", lambda m: m.response_mime_type == "application/json"),
    ("ollama", lambda m: m.format == "json"),
])
def test_json_mode_is_set_for_each_provider(monkeypatch, provider, check):
    for key in ("GROQ_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY"):
        monkeypatch.setenv(key, "test-key")
    model = build_chat_model(Choice(provider, "some-model"), json_mode=True)
    assert check(model)


def test_openrouter_general_asks_for_low_reasoning(monkeypatch):
    from app.models import OPENROUTER_GENERAL
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    model = build_chat_model(Choice("openrouter", OPENROUTER_GENERAL), json_mode=True)
    assert model.extra_body == {"reasoning": {"effort": "low"}}


def test_groq_gpt_oss_uses_low_reasoning(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    model = build_chat_model(Choice("groq", "openai/gpt-oss-120b"))
    assert model.reasoning_effort == "low"
