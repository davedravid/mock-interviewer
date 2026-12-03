"""Saving a session as it runs, syncing later and deleting everything.

The interview always writes a local JSON copy first, so nothing is lost if
Supabase is down (for example when the free project is paused). The copy
carries a "synced" flag. The sync command uploads every copy that is not
synced yet.

Every write is an upsert on the table's key, so saving the same session
again, a retry or a sync never creates duplicate rows.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

from app.interview.transcript import TRANSCRIPT_DIR, save_transcript
from app.storage.rows import question_rows, resume_row, session_row, turn_rows
from app.storage.supabase_store import TABLES, Store, StoreError

OFFLINE_WARNING = ("WARNING: Supabase is unreachable ({reason}). The interview goes on and every answer is "
                   "still saved locally in {path}. Upload it later with:  uv run python -m app.cli sync")


def upload(store: Store, user_id: str, values: dict[str, Any]) -> None:
    """Write one session to Supabase. Parents first, so every foreign key exists."""
    setup = values["setup"]
    store.upsert("users", [{"user_id": user_id, "display_name": setup["candidate_name"]}])
    resume = resume_row(user_id, setup)
    if resume:
        store.upsert("resumes", [resume])
    store.upsert("sessions", [session_row(user_id, values, resume["resume_id"] if resume else None)])
    store.upsert("question_records", question_rows(user_id, values))
    store.upsert("turns", turn_rows(user_id, values))


class SessionSaver:
    """Used by the interview CLI after every answer and once at the end.

    After the first failure it stops trying Supabase for the rest of the
    session, so a paused project never slows the interview down. The final
    save tries once more.
    """

    def __init__(self, store_factory: Callable[[], Store], user_id: str, folder: Path = TRANSCRIPT_DIR,
                 warn: Callable[[str], None] = print):
        self.store_factory, self.user_id, self.folder, self.warn = store_factory, user_id, Path(folder), warn
        self._store: Store | None = None
        self.offline_reason: str | None = None

    def _upload(self, values: dict[str, Any]) -> None:
        if self._store is None:
            self._store = self.store_factory()
        upload(self._store, self.user_id, values)

    def save(self, values: dict[str, Any], *, final: bool = False) -> tuple[Path, bool]:
        """Save locally and, if possible, to Supabase. Returns (local path, synced)."""
        synced = False
        if self.offline_reason is None or final:
            try:
                self._upload(values)
                synced = True
            except StoreError as exc:
                if self.offline_reason is None:
                    self.offline_reason = str(exc)
                    path = self.folder / f"{values['session_id']}.json"
                    self.warn(OFFLINE_WARNING.format(reason=exc, path=path))
        return save_transcript(values, self.folder, synced=synced), synced


def unsynced(folder: Path = TRANSCRIPT_DIR) -> list[Path]:
    folder = Path(folder)
    if not folder.exists():
        return []
    return [p for p in sorted(folder.glob("*.json")) if not json.loads(p.read_text(encoding="utf-8")).get("synced")]


def sync_unsynced(store: Store, user_id: str, folder: Path = TRANSCRIPT_DIR,
                  load_values: Callable[[str], dict[str, Any] | None] | None = None) -> tuple[list[str], str | None]:
    """Upload every local session not yet in Supabase.

    load_values gives the full saved state for a session id when it is still
    in the local session database; that state also holds the resume text,
    which the JSON copy leaves out. Returns (session ids uploaded, the error
    that stopped it, if any).
    """
    done: list[str] = []
    for path in unsynced(folder):
        doc = json.loads(path.read_text(encoding="utf-8"))
        values = (load_values(doc["session_id"]) if load_values else None) or doc
        if (doc.get("setup") or {}).get("practice_test"):
            # mark-test sets the flag on the JSON copy; the session database may not have it.
            values = {**values, "setup": {**values["setup"], "practice_test": True}}
        try:
            upload(store, user_id, values)
        except StoreError as exc:
            return done, str(exc)
        doc["synced"] = True
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
        done.append(doc["session_id"])
    return done, None


def remote_counts(store: Store, user_id: str) -> dict[str, int]:
    return {t: store.count(t, user_id) for t in TABLES}


def local_files(folder: Path, sessions_db: Path) -> list[Path]:
    files = sorted(Path(folder).glob("*.json")) if Path(folder).exists() else []
    db = Path(sessions_db)
    files += [p for p in (db, db.with_name(db.name + "-wal"), db.with_name(db.name + "-shm")) if p.exists()]
    return files


def delete_my_data(store: Store, user_id: str, folder: Path, sessions_db: Path) -> list[Path]:
    """Delete the user's rows in Supabase, then the local copies. Returns the local files removed.

    Supabase goes first. If it fails, nothing local is touched, so running
    the command again later still removes everything.
    """
    store.delete_user(user_id)
    removed = local_files(folder, sessions_db)
    for p in removed:
        p.unlink()
    return removed
