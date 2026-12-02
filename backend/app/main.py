"""The web server. For now it only answers "are you alive?"."""

import logging

from fastapi import FastAPI

from app.settings import load_settings

load_settings()
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="mock-interviewer")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "phase": 0}
