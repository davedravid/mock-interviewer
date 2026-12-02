import pytest

from app import models


@pytest.fixture(autouse=True)
def fresh_breaker_and_pacer(monkeypatch):
    """Each test starts with no remembered failures or token usage."""
    monkeypatch.setattr(models, "BREAKER", models.CircuitBreaker())
    monkeypatch.setattr(models, "PACER", models.TokenPacer())
