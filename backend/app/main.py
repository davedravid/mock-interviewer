"""The web server: a health check and the voice page.

Start it with:  uv run python -m app.cli web
"""

import logging

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.settings import load_settings
from app.web.routes import STATIC_DIR, router

load_settings()
logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = FastAPI(title="mock-interviewer")
app.include_router(router)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "phase": 4}
