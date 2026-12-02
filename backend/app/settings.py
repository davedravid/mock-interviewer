"""Loads .env from the repo root once, so every module sees the same settings.

Secrets only ever come from environment variables. Nothing here prints them.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = REPO_ROOT / ".env"

log = logging.getLogger("mock_interviewer.settings")

_loaded = False


def load_settings() -> None:
    """Read .env into the environment. Safe to call many times."""
    global _loaded
    if _loaded:
        return
    load_dotenv(ENV_FILE, override=False)

    # LangSmith tracing with no key only produces warnings on every call,
    # so switch it off until a key is pasted into .env.
    if os.getenv("LANGSMITH_TRACING", "").lower() == "true" and not os.getenv("LANGSMITH_API_KEY"):
        os.environ["LANGSMITH_TRACING"] = "false"
        log.info("LANGSMITH_API_KEY is empty, tracing is off for now")

    _loaded = True


def env(name: str, default: str = "") -> str:
    load_settings()
    return os.getenv(name, default).strip()
