"""Local cache for company briefs, so repeat sessions do not spend searches.

Two kinds of entries, both kept for 7 days:
- company facts (what it does, products, recent news): one file per company
- role facts: one file per company + role

Files live in backend/.cache/briefs/, which git ignores.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger("mock_interviewer.research")

CACHE_DAYS = 7
# Bump this whenever the brief format changes. Files with any other version
# (or none, from before step 1.1b) are ignored and researched again.
# v2: source labels, several sources per fact, official site.
# v3: how the official site was found, wrong-company status, smaller prompts.
CACHE_VERSION = 3
DEFAULT_DIR = Path(__file__).resolve().parents[2] / ".cache" / "briefs"


def slug(text: str) -> str:
    """'  Razorpay ' and 'razorpay' become the same key."""
    return re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-") or "unknown"


class BriefCache:
    def __init__(self, folder: Path = DEFAULT_DIR, days: int = CACHE_DAYS):
        self.folder = Path(folder)
        self.days = days

    def _path(self, kind: str, company: str, role: str | None = None) -> Path:
        name = slug(company) if role is None else f"{slug(company)}__{slug(role)}"
        return self.folder / kind / f"{name}.json"

    def get(self, kind: str, company: str, role: str | None = None, now: datetime | None = None) -> dict | None:
        path = self._path(kind, company, role)
        if not path.is_file():
            return None
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
            cached_at = datetime.fromisoformat(entry["cached_at"])
        except Exception:  # noqa: BLE001
            log.warning("ignoring broken cache file %s", path.name)
            return None
        if entry.get("version") != CACHE_VERSION:
            log.info("cache file %s is an older format, researching again", path.name)
            return None
        now = now or datetime.now(timezone.utc)
        if now - cached_at > timedelta(days=self.days):
            return None
        return entry["data"]

    def put(self, kind: str, company: str, data: dict, role: str | None = None, now: datetime | None = None) -> None:
        path = self._path(kind, company, role)
        path.parent.mkdir(parents=True, exist_ok=True)
        now = now or datetime.now(timezone.utc)
        entry = {"version": CACHE_VERSION, "cached_at": now.isoformat(), "data": data}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(entry, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)  # swap in one step so a crash never leaves half a file
