"""The one place that knows which AI models we use.

The rest of the app asks for a ROLE (like "interviewer" or "grader"), never a
model name. Each role has an ordered list of providers. If the first one is
rate limited, times out or is down, we try the next one and log which provider
actually answered.

Errors that would fail on every provider (a bad request, a wrong key) are not
retried. They stop right away so the real problem is visible.

Three protections sit in front of every call, each tracked per provider AND
model (free-tier limits are per model):
- Short waits: if a rate limit says "try again in 10 seconds or less", wait
  that long and retry the same model once. This does not count as a failure.
- Token pacer: keeps a 60-second running count of tokens for models with a
  known per-minute limit (Groq gpt-oss: 8,000). If a call would go over, wait
  up to 20 seconds; if longer, move to the next model.
- Circuit breaker: 3 temporary failures in a row means that model is skipped
  for 10 minutes, then gets one trial call.

The embedder has NO fallback. Different embedding models turn text into
different number spaces, and mixing them breaks memory search. Changing it is
a deliberate migration, not something that happens silently.
"""

from __future__ import annotations

import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from app.settings import env

log = logging.getLogger("mock_interviewer.models")
token_log = logging.getLogger("mock_interviewer.tokens")

TIMEOUT_SECONDS = 30
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
MAX_OUTPUT_TOKENS = 4096

SHORT_WAIT_LIMIT = 10.0  # seconds; longer rate-limit waits fall back instead
PACER_MAX_WAIT = 20.0  # seconds the pacer will wait before moving on
PACER_WINDOW = 60.0
PACER_OUTPUT_ALLOWANCE = 800  # tokens assumed for the reply when estimating a call
BREAKER_THRESHOLD = 3
BREAKER_COOLDOWN = 600.0  # 10 minutes


@dataclass(frozen=True)
class Choice:
    provider: str  # "gemini", "groq", "openrouter" or "ollama"
    model: str

    def label(self) -> str:
        return f"{self.provider}:{self.model}"


# ---------------------------------------------------------------------------
# Model names live ONLY in this block.
# ---------------------------------------------------------------------------
GEMINI_FLASH = "gemini-3.8-flash"
GROQ_GPT_OSS = "openai/gpt-oss-120b"
# Picked 2026-12-02 for the planner: fast, no reasoning tokens, JSON mode works.
# Groq limits are per model, so it has its own budget and does not use up
# the interviewer's gpt-oss-120b tokens.
GROQ_FAST = "qwen/qwen3.8-27b"
# Picked 2026-12-02: the only free model that answered in JSON mode. Gemma free
# was rate limited, ERNIE 429, Flint timed out.
OPENROUTER_GENERAL = "nvidia/nemotron-3.5-super-vl:free"
OPENROUTER_NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b:free"
OLLAMA_CHAT = "llama3.2"
OLLAMA_EMBED = "nomic-embed-text"
# Speech to text, used only when the browser cannot recognise speech itself.
# Checked 2026-12-09 against Groq's model list: the turbo model is the fast one.
GROQ_WHISPER = "whisper-large-v3-turbo"

CHAT_ROLES: dict[str, list[Choice]] = {
    "interviewer": [
        Choice("groq", GROQ_GPT_OSS),
        Choice("gemini", GEMINI_FLASH),
        Choice("openrouter", OPENROUTER_GENERAL),
        Choice("ollama", OLLAMA_CHAT),
    ],
    "planner": [
        Choice("gemini", GEMINI_FLASH),
        Choice("groq", GROQ_FAST),
        Choice("openrouter", OPENROUTER_GENERAL),
        Choice("ollama", OLLAMA_CHAT),
    ],
    # Sorts each answer during the interview. Must be fast with no hidden
    # thinking, and on a different Groq model than the interviewer so the two
    # do not share one per-minute token budget.
    "triage": [
        Choice("groq", GROQ_FAST),
        Choice("gemini", GEMINI_FLASH),
        Choice("openrouter", OPENROUTER_GENERAL),
        Choice("ollama", OLLAMA_CHAT),
    ],
    "grader": [
        Choice("gemini", GEMINI_FLASH),
        Choice("openrouter", OPENROUTER_NEMOTRON),
        Choice("groq", GROQ_GPT_OSS),
    ],
    # Starts on a different provider than the grader so the two opinions
    # do not come from the same model by default.
    "second_grader": [
        Choice("groq", GROQ_GPT_OSS),
        Choice("openrouter", OPENROUTER_NEMOTRON),
        Choice("gemini", GEMINI_FLASH),
    ],
    # Judges the interviewer's follow-ups in the step 3.3 eval. Never the
    # interviewer's own Groq model, so it is not marking its own work.
    "eval_judge": [
        Choice("gemini", GEMINI_FLASH),
        Choice("openrouter", OPENROUTER_NEMOTRON),
        Choice("groq", GROQ_FAST),
    ],
}

EMBEDDER = Choice("ollama", OLLAMA_EMBED)  # one model, no fallback
TRANSCRIBER = Choice("groq", GROQ_WHISPER)  # the voice page's fallback; the browser does it first
GROQ_TRANSCRIBE_URL = "https://api.groq.com/openai/v1/audio/transcriptions"

ROLES = [*CHAT_ROLES, "embedder", "transcriber"]

# Per-model settings. tokens_per_minute feeds the pacer.
MODEL_SETTINGS: dict[str, dict[str, Any]] = {
    # Free tier: 8,000 tokens per minute. Low reasoning keeps hidden
    # "thinking" tokens small so the answer is not cut off.
    f"groq:{GROQ_GPT_OSS}": {"tokens_per_minute": 8000, "reasoning_effort": "low"},
    # Free tier: 8,000 tokens per minute (read from Groq's rate-limit headers, 2026-12-02).
    f"groq:{GROQ_FAST}": {"tokens_per_minute": 8000},
    # On 2026-12-02 it spent all 4,096 output tokens thinking and returned nothing.
    f"openrouter:{OPENROUTER_GENERAL}": {"reasoning_effort": "low"},
}
# ---------------------------------------------------------------------------

PROVIDER_KEYS = {
    "gemini": "GEMINI_API_KEY",
    "groq": "GROQ_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "ollama": None,  # local, no key
}


class MissingKey(Exception):
    """The provider has no API key in .env, so we skip it."""


class AllProvidersFailed(Exception):
    """Every provider for a role was skipped or hit a temporary failure."""

    def __init__(self, role: str, reasons: list[str]):
        self.role = role
        self.reasons = reasons
        super().__init__("; ".join(reasons) or "no provider had a key")


def ollama_base_url() -> str:
    return env("OLLAMA_BASE_URL", "http://127.0.0.1:11434")


def build_chat_model(choice: Choice, json_mode: bool = False) -> BaseChatModel:
    """Turn a Choice into a LangChain chat model. Raises MissingKey if no key.

    json_mode tells the provider to reply with valid JSON only.
    max_retries=0 because our own loop decides what happens next.
    """
    key_name = PROVIDER_KEYS[choice.provider]
    key = env(key_name) if key_name else ""
    if key_name and not key:
        raise MissingKey(f"{key_name} is empty in .env")
    settings = MODEL_SETTINGS.get(choice.label(), {})
    json_format = {"response_format": {"type": "json_object"}} if json_mode else {}

    if choice.provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        extra = {"response_mime_type": "application/json"} if json_mode else {}
        return ChatGoogleGenerativeAI(
            model=choice.model, google_api_key=key, timeout=TIMEOUT_SECONDS, max_retries=0,
            max_output_tokens=MAX_OUTPUT_TOKENS, **extra,
        )
    if choice.provider == "groq":
        from langchain_groq import ChatGroq

        extra = {"reasoning_effort": settings["reasoning_effort"]} if "reasoning_effort" in settings else {}
        return ChatGroq(
            model=choice.model, api_key=key, timeout=TIMEOUT_SECONDS, max_retries=0,
            max_tokens=MAX_OUTPUT_TOKENS, model_kwargs=json_format, **extra,
        )
    if choice.provider == "openrouter":
        from langchain_openai import ChatOpenAI

        # OpenRouter takes reasoning effort as {"reasoning": {"effort": ...}}.
        extra = {"extra_body": {"reasoning": {"effort": settings["reasoning_effort"]}}} \
            if "reasoning_effort" in settings else {}
        return ChatOpenAI(
            model=choice.model, api_key=key, base_url=OPENROUTER_BASE_URL, timeout=TIMEOUT_SECONDS,
            max_retries=0, max_tokens=MAX_OUTPUT_TOKENS, model_kwargs=json_format, **extra,
        )
    if choice.provider == "ollama":
        from langchain_ollama import ChatOllama

        extra = {"format": "json"} if json_mode else {}
        return ChatOllama(
            model=choice.model, base_url=ollama_base_url(), num_predict=MAX_OUTPUT_TOKENS,
            client_kwargs={"timeout": TIMEOUT_SECONDS * 4}, **extra,  # local and slower on a laptop
        )
    raise ValueError(f"Unknown provider {choice.provider}")


# --- understanding errors ---------------------------------------------------

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504, 529}
RETRYABLE_NAME_PARTS = (
    "ratelimit", "timeout", "resourceexhausted", "serviceunavailable", "internalserver",
    "servererror", "apiconnection", "connecterror", "connectionerror", "overloaded",
)


def _error_chain(exc: BaseException) -> Iterable[BaseException]:
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        exc = exc.__cause__ or exc.__context__


def _status_of(exc: BaseException) -> int | None:
    for attr in ("status_code", "code", "status"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def is_temporary(exc: BaseException) -> bool:
    """True for rate limits, timeouts, outages and connection drops."""
    for e in _error_chain(exc):
        if isinstance(e, (TimeoutError, ConnectionError)):
            return True
        if _status_of(e) in RETRYABLE_STATUS:
            return True
        name = type(e).__name__.lower()
        if any(part in name for part in RETRYABLE_NAME_PARTS):
            return True
    return False


_RETRY_IN = re.compile(r"try again in\s*(?:(\d+)m)?\s*([\d.]+)\s*(ms|s)\b", re.IGNORECASE)


def retry_after(exc: BaseException) -> float | None:
    """Seconds a rate-limit error asks us to wait, if it says."""
    for e in _error_chain(exc):
        match = _RETRY_IN.search(str(e))
        if match:
            minutes, value, unit = match.groups()
            seconds = float(value) / (1000 if unit.lower() == "ms" else 1)
            return seconds + 60 * int(minutes or 0)
        headers = getattr(getattr(e, "response", None), "headers", None)
        if headers:
            raw = headers.get("retry-after")
            try:
                return float(raw) if raw is not None else None
            except ValueError:
                pass
    return None


def is_cut_off(exc: BaseException) -> bool:
    """True when the model used up its output limit before finishing the reply."""
    for e in _error_chain(exc):
        if type(e).__name__ == "LengthFinishReasonError" or "length limit was reached" in str(e).lower():
            return True
    return False


def describe_error(exc: BaseException) -> str:
    """A short plain reason, like 'tokens-per-minute limit' or 'busy (503)'."""
    if is_cut_off(exc):
        return "reply cut off by the length limit"
    text = " ".join(str(e) for e in _error_chain(exc)).lower()
    status = next((s for s in (_status_of(e) for e in _error_chain(exc)) if s), None)
    if "tokens per minute" in text or "(tpm)" in text:
        return "tokens-per-minute limit"
    if "requests per minute" in text or "(rpm)" in text:
        return "requests-per-minute limit"
    if "per day" in text or "(tpd)" in text or "(rpd)" in text:
        return "daily limit reached"
    if status == 429 or "rate limit" in text or "ratelimit" in type(exc).__name__.lower():
        return "rate limit"
    if status == 503 or "unavailable" in text or "high demand" in text:
        return "busy (503)"
    if status == 504 or "deadline" in text:
        return "deadline exceeded (504)"
    if status and status >= 500:
        return f"server error ({status})"
    if isinstance(exc, TimeoutError) or "timeout" in text or "timed out" in text:
        return "timed out"
    if "connect" in text:
        return "could not connect"
    return short_reason(exc)


def short_reason(exc: BaseException) -> str:
    status = _status_of(exc)
    text = str(exc).splitlines()[0] if str(exc) else ""
    bits = [type(exc).__name__]
    if status:
        bits.append(str(status))
    if text:
        bits.append(text[:160])
    return " ".join(bits)


# --- token counting, pacing and the circuit breaker ---------------------------


def estimate_tokens(messages: Any) -> int:
    """Rough count before a call: about 4 characters per token."""
    if isinstance(messages, str):
        chars = len(messages)
    else:
        chars = sum(len(getattr(m, "content", "") or "") if not isinstance(m, str) else len(m) for m in messages)
    return max(1, chars // 4)


@dataclass
class Usage:
    input: int | None = None
    output: int | None = None
    thinking: int | None = None

    @property
    def total(self) -> int | None:
        if self.input is None and self.output is None:
            return None
        return (self.input or 0) + (self.output or 0)


def usage_of(response: Any) -> Usage:
    meta = getattr(response, "usage_metadata", None) or {}
    details = meta.get("output_token_details") or {}
    return Usage(meta.get("input_tokens"), meta.get("output_tokens"), details.get("reasoning"))


class TokenPacer:
    """Keeps a 60-second running count of tokens per provider and model."""

    def __init__(self, limits: dict[str, int] | None = None, window: float = PACER_WINDOW):
        if limits is None:
            limits = {k: v["tokens_per_minute"] for k, v in MODEL_SETTINGS.items() if "tokens_per_minute" in v}
        self.limits = limits
        self.window = window
        self._used: dict[str, deque[tuple[float, int]]] = {}

    def _trim(self, label: str, now: float) -> deque[tuple[float, int]]:
        q = self._used.setdefault(label, deque())
        while q and now - q[0][0] >= self.window:
            q.popleft()
        return q

    def wait_needed(self, label: str, tokens: int, now: float) -> float:
        """Seconds to wait before a call of this size fits the per-minute limit."""
        limit = self.limits.get(label)
        if limit is None:
            return 0.0
        q = self._trim(label, now)
        used = sum(t for _, t in q)
        if used + tokens <= limit:
            return 0.0
        freed = 0
        for when, t in q:  # oldest first: wait until enough has rolled off
            freed += t
            if used - freed + tokens <= limit:
                return max(0.0, when + self.window - now)
        return self.window

    def record(self, label: str, tokens: int, now: float) -> None:
        if label in self.limits:
            self._trim(label, now).append((now, tokens))


@dataclass
class _BreakerState:
    failures: int = 0
    open_until: float = 0.0


class CircuitBreaker:
    """Skips a provider and model for a while after repeated temporary failures."""

    def __init__(self, threshold: int = BREAKER_THRESHOLD, cooldown: float = BREAKER_COOLDOWN):
        self.threshold = threshold
        self.cooldown = cooldown
        self._state: dict[str, _BreakerState] = {}

    def open_until(self, label: str, now: float) -> float | None:
        """When this model can be tried again, or None if it can be tried now."""
        s = self._state.get(label)
        if s and s.open_until > now:
            return s.open_until
        return None

    def success(self, label: str) -> None:
        self._state.pop(label, None)

    def failure(self, label: str, now: float) -> bool:
        """Count a temporary failure. Returns True if this opens the breaker."""
        s = self._state.setdefault(label, _BreakerState())
        s.failures += 1
        if s.failures >= self.threshold:
            s.open_until = now + self.cooldown  # after this, one trial call
            return True
        return False


BREAKER = CircuitBreaker()
PACER = TokenPacer()


def _clock_text(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M")


# --- the role model ----------------------------------------------------------

_last_used: dict[str, Choice] = {}


class RoleChat:
    """A chat model for one role that walks its provider list on failure."""

    def __init__(
        self,
        role: str,
        choices: list[Choice],
        builder: Callable[..., BaseChatModel] = build_chat_model,
        *,
        json_mode: bool = False,
        breaker: CircuitBreaker | None = None,
        pacer: TokenPacer | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.role = role
        self.choices = choices
        self._builder = builder
        self.json_mode = json_mode
        self.breaker = breaker if breaker is not None else BREAKER
        self.pacer = pacer if pacer is not None else PACER
        self.clock = clock
        self.sleep = sleep
        self.last_used: Choice | None = None
        self.last_usage: Usage | None = None

    def _build(self, choice: Choice) -> BaseChatModel:
        if self.json_mode:
            return self._builder(choice, json_mode=True)
        return self._builder(choice)

    def _record(self, choice: Choice, failures: list[str], response: BaseMessage, estimate: int) -> BaseMessage:
        self.last_used = choice
        _last_used[self.role] = choice
        usage = usage_of(response)
        self.last_usage = usage
        self.breaker.success(choice.label())
        self.pacer.record(choice.label(), usage.total or estimate + PACER_OUTPUT_ALLOWANCE, self.clock())
        if failures:
            log.warning("role=%s used %s after: %s", self.role, choice.label(), "; ".join(failures))
        token_log.info(
            "role=%s %s tokens in=%s out=%s thinking=%s",
            self.role, choice.label(),
            usage.input if usage.input is not None else f"~{estimate}",
            usage.output if usage.output is not None else "?",
            usage.thinking if usage.thinking is not None else 0,
        )
        if self.role == "second_grader":
            grader = _last_used.get("grader")
            if grader and grader.provider == choice.provider:
                log.warning(
                    "second_grader and grader both used %s, the second opinion is less independent",
                    choice.provider,
                )
        response.response_metadata["provider_used"] = choice.label()
        return response

    def _attempts(self, messages: Any, failures: list[str]):
        """Yield (choice, model, estimate) for each model that may be called now."""
        estimate = estimate_tokens(messages)
        for choice in self.choices:
            label = choice.label()
            until = self.breaker.open_until(label, self.clock())
            if until is not None:
                failures.append(f"{label}: skipped after {self.breaker.threshold} failures in a row "
                                f"(back at {_clock_text(until)})")
                log.info("role=%s skip %s, failing repeatedly, back at %s", self.role, label, _clock_text(until))
                continue
            try:
                model = self._build(choice)
            except MissingKey as e:
                log.info("role=%s skip %s (%s)", self.role, label, e)
                continue
            wait = self.pacer.wait_needed(label, estimate + PACER_OUTPUT_ALLOWANCE, self.clock())
            if wait > PACER_MAX_WAIT:
                failures.append(f"{label}: tokens-per-minute budget full (would wait {wait:.0f}s)")
                log.info("role=%s skip %s, per-minute token budget full for %.0fs", self.role, label, wait)
                continue
            if wait > 0:
                log.info("role=%s waiting %.1fs to stay under the %s per-minute token limit", self.role, wait, label)
                self.sleep(wait)
            yield choice, model, estimate

    def _on_error(self, choice: Choice, exc: Exception, failures: list[str], first_try: bool) -> bool:
        """Handle a failed call. Returns True to retry the same model once."""
        label = choice.label()
        if is_cut_off(exc):
            # The model is up but this reply ran out of room. Try the next
            # model; it does not count toward the breaker.
            log.warning("role=%s %s: reply cut off by the length limit, trying the next model", self.role, label)
            failures.append(f"{label}: reply cut off by the length limit")
            return False
        if not is_temporary(exc):
            log.error("role=%s %s failed, not retrying: %s", self.role, label, short_reason(exc))
            raise exc
        wait = retry_after(exc)
        if first_try and wait is not None and wait <= SHORT_WAIT_LIMIT:
            log.info("role=%s %s says try again in %.1fs, waiting and retrying once (%s)",
                     self.role, label, wait, describe_error(exc))
            self.sleep(wait)
            return True  # a short wait does not count toward the breaker
        failures.append(f"{label}: {describe_error(exc)}")
        if self.breaker.failure(label, self.clock()):
            log.warning("role=%s %s failed %d times in a row, skipping it for %d minutes (until %s)",
                        self.role, label, self.breaker.threshold, self.breaker.cooldown // 60,
                        _clock_text(self.clock() + self.breaker.cooldown))
        return False

    def invoke(self, messages: Any, **kwargs) -> BaseMessage:
        failures: list[str] = []
        for choice, model, estimate in self._attempts(messages, failures):
            for first_try in (True, False):
                try:
                    return self._record(choice, failures, model.invoke(messages, **kwargs), estimate)
                except Exception as exc:  # noqa: BLE001
                    if not self._on_error(choice, exc, failures, first_try):
                        break
        raise AllProvidersFailed(self.role, failures)

    async def ainvoke(self, messages: Any, **kwargs) -> BaseMessage:
        failures: list[str] = []
        for choice, model, estimate in self._attempts(messages, failures):
            for first_try in (True, False):
                try:
                    return self._record(choice, failures, await model.ainvoke(messages, **kwargs), estimate)
                except Exception as exc:  # noqa: BLE001
                    if not self._on_error(choice, exc, failures, first_try):
                        break
        raise AllProvidersFailed(self.role, failures)


def get_chat(role: str, json_mode: bool = False) -> RoleChat:
    if role not in CHAT_ROLES:
        raise ValueError(f"Unknown chat role {role}. Known roles: {', '.join(CHAT_ROLES)}")
    return RoleChat(role, CHAT_ROLES[role], json_mode=json_mode)


def embedder_label() -> str:
    """Which model made an embedding, stored next to it so vectors from different models are never mixed."""
    return EMBEDDER.label()


def get_embedder() -> Embeddings:
    from langchain_ollama import OllamaEmbeddings

    return OllamaEmbeddings(model=EMBEDDER.model, base_url=ollama_base_url())


def all_choices() -> list[Choice]:
    """Every distinct provider and model pair, for the provider check script."""
    seen: list[Choice] = []
    for choices in CHAT_ROLES.values():
        for c in choices:
            if c not in seen:
                seen.append(c)
    return seen


class TranscribeError(Exception):
    pass


def transcribe(audio: bytes, filename: str = "answer.webm", language: str = "en", client=None, prompt: str = "") -> str:
    """Speech to text with Groq Whisper. Raises TranscribeError with a short reason.

    prompt: a short list of words to expect (names, terms), so Whisper spells them right.
    """
    import httpx

    key = env("GROQ_API_KEY")
    if not key:
        raise TranscribeError("GROQ_API_KEY is empty in .env")
    if not audio:
        raise TranscribeError("no audio was recorded")
    client = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        r = client.post(GROQ_TRANSCRIBE_URL, headers={"Authorization": f"Bearer {key}", "User-Agent": "mock-interviewer"},
                        data={"model": TRANSCRIBER.model, "language": language, "response_format": "json",
                              "temperature": "0", **({"prompt": prompt} if prompt else {})},
                        files={"file": (filename, audio)})
    except httpx.HTTPError as exc:
        raise TranscribeError(f"{TRANSCRIBER.label()} unreachable: {type(exc).__name__}") from None
    if r.status_code != 200:
        raise TranscribeError(f"{TRANSCRIBER.label()} answered {r.status_code}")
    return (r.json().get("text") or "").strip()
