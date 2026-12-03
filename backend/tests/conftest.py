import os

# Tests use fake models; they must never send traces to LangSmith. This runs
# before .env is read, and .env never overrides a variable already set.
os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING_V2"] = "false"

import pytest  # noqa: E402

from app import models  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_breaker_and_pacer(monkeypatch):
    """Each test starts with no remembered failures or token usage."""
    monkeypatch.setattr(models, "BREAKER", models.CircuitBreaker())
    monkeypatch.setattr(models, "PACER", models.TokenPacer())
