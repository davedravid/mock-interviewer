"""The one place that knows which AI models we use.

The rest of the app asks for a ROLE (like "interviewer" or "grader"), never a
model name. Each role has an ordered list of providers. If the first one is
rate limited, times out or is down, we try the next one and log which provider
actually answered.

Errors that would fail on every provider (a bad request, a wrong key) are not
retried. They stop right away so the real problem is visible.

The embedder has NO fallback. Different embedding models turn text into
different number spaces, and mixing them breaks memory search. Changing it is
a deliberate migration, not something that happens silently.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable

from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage

from app.settings import env

log = logging.getLogger("mock_interviewer.models")

TIMEOUT_SECONDS = 30
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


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
OPENROUTER_GEMMA = "google/gemma-4-31b-it:free"
OPENROUTER_NEMOTRON = "nvidia/nemotron-3-ultra-550b-a55b:free"
OLLAMA_CHAT = "llama3.2"
OLLAMA_EMBED = "nomic-embed-text"

CHAT_ROLES: dict[str, list[Choice]] = {
    "interviewer": [
        Choice("groq", GROQ_GPT_OSS),
        Choice("gemini", GEMINI_FLASH),
        Choice("openrouter", OPENROUTER_GEMMA),
        Choice("ollama", OLLAMA_CHAT),
    ],
    "planner": [
        Choice("gemini", GEMINI_FLASH),
        Choice("openrouter", OPENROUTER_GEMMA),
        Choice("groq", GROQ_GPT_OSS),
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
}

EMBEDDER = Choice("ollama", OLLAMA_EMBED)  # one model, no fallback

ROLES = [*CHAT_ROLES, "embedder"]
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


def ollama_base_url() -> str:
    return env("OLLAMA_BASE_URL", "http://127.0.0.1:11434")


def build_chat_model(choice: Choice) -> BaseChatModel:
    """Turn a Choice into a LangChain chat model. Raises MissingKey if no key.

    max_retries=0 because our own fallback loop decides what happens next.
    Otherwise each SDK would quietly retry for a long time first.
    """
    key_name = PROVIDER_KEYS[choice.provider]
    key = env(key_name) if key_name else ""
    if key_name and not key:
        raise MissingKey(f"{key_name} is empty in .env")

    if choice.provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        return ChatGoogleGenerativeAI(
            model=choice.model, google_api_key=key, timeout=TIMEOUT_SECONDS, max_retries=0
        )
    if choice.provider == "groq":
        from langchain_groq import ChatGroq

        return ChatGroq(model=choice.model, api_key=key, timeout=TIMEOUT_SECONDS, max_retries=0)
    if choice.provider == "openrouter":
        from langchain_openai import ChatOpenAI

        return ChatOpenAI(
            model=choice.model,
            api_key=key,
            base_url=OPENROUTER_BASE_URL,
            timeout=TIMEOUT_SECONDS,
            max_retries=0,
        )
    if choice.provider == "ollama":
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=choice.model,
            base_url=ollama_base_url(),
            client_kwargs={"timeout": TIMEOUT_SECONDS * 4},  # local and slower on a laptop
        )
    raise ValueError(f"Unknown provider {choice.provider}")


# --- deciding whether to fall back -----------------------------------------

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504, 529}
RETRYABLE_NAME_PARTS = (
    "ratelimit",
    "timeout",
    "resourceexhausted",
    "serviceunavailable",
    "internalserver",
    "servererror",
    "apiconnection",
    "connecterror",
    "connectionerror",
    "overloaded",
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


def short_reason(exc: BaseException) -> str:
    status = _status_of(exc)
    text = str(exc).splitlines()[0] if str(exc) else ""
    bits = [type(exc).__name__]
    if status:
        bits.append(str(status))
    if text:
        bits.append(text[:160])
    return " ".join(bits)


# --- the role model ----------------------------------------------------------

_last_used: dict[str, Choice] = {}


class RoleChat:
    """A chat model for one role that walks its provider list on failure."""

    def __init__(self, role: str, choices: list[Choice], builder=build_chat_model):
        self.role = role
        self.choices = choices
        self._builder = builder
        self.last_used: Choice | None = None

    def _attempts(self):
        for choice in self.choices:
            try:
                yield choice, self._builder(choice)
            except MissingKey as e:
                log.info("role=%s skip %s (%s)", self.role, choice.label(), e)

    def _record(self, choice: Choice, failures: list[str], response: BaseMessage) -> BaseMessage:
        self.last_used = choice
        _last_used[self.role] = choice
        if failures:
            log.warning(
                "role=%s used %s after fallback: %s", self.role, choice.label(), "; ".join(failures)
            )
        else:
            log.info("role=%s used %s", self.role, choice.label())
        if self.role == "second_grader":
            grader = _last_used.get("grader")
            if grader and grader.provider == choice.provider:
                log.warning(
                    "second_grader and grader both used %s, the second opinion is less independent",
                    choice.provider,
                )
        response.response_metadata["provider_used"] = choice.label()
        return response

    def _handle(self, choice: Choice, exc: Exception, failures: list[str]) -> None:
        if not is_temporary(exc):
            log.error("role=%s %s failed, not retrying: %s", self.role, choice.label(), short_reason(exc))
            raise exc
        failures.append(f"{choice.label()} {short_reason(exc)}")

    def _give_up(self, failures: list[str]):
        detail = "; ".join(failures) or "no provider had a key"
        return AllProvidersFailed(f"role={self.role}: {detail}")

    def invoke(self, messages: Any, **kwargs) -> BaseMessage:
        failures: list[str] = []
        for choice, model in self._attempts():
            try:
                return self._record(choice, failures, model.invoke(messages, **kwargs))
            except Exception as exc:  # noqa: BLE001
                self._handle(choice, exc, failures)
        raise self._give_up(failures)

    async def ainvoke(self, messages: Any, **kwargs) -> BaseMessage:
        failures: list[str] = []
        for choice, model in self._attempts():
            try:
                return self._record(choice, failures, await model.ainvoke(messages, **kwargs))
            except Exception as exc:  # noqa: BLE001
                self._handle(choice, exc, failures)
        raise self._give_up(failures)


def get_chat(role: str) -> RoleChat:
    if role not in CHAT_ROLES:
        raise ValueError(f"Unknown chat role {role}. Known roles: {', '.join(CHAT_ROLES)}")
    return RoleChat(role, CHAT_ROLES[role])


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
