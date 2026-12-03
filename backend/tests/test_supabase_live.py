"""ONE live test against the real Supabase project. Skipped unless SUPABASE_LIVE_TEST=1.

    $env:SUPABASE_LIVE_TEST = "1"; uv run pytest tests/test_supabase_live.py -v

It saves a short scripted session under a throwaway user id (never your
LOCAL_USER_ID), reads it back, saves it again to prove nothing duplicates,
then deletes that user, which removes every row it made.
"""

import os
import uuid

import pytest

from app.settings import load_settings

load_settings()
pytestmark = pytest.mark.skipif(os.getenv("SUPABASE_LIVE_TEST") != "1", reason="set SUPABASE_LIVE_TEST=1 to run")


def test_a_scripted_session_round_trips_through_supabase():
    from app.storage.sessions import remote_counts, upload
    from app.storage.supabase_store import SupabaseStore
    from test_storage import RESUME, played

    store, user = SupabaseStore(), str(uuid.uuid4())
    values = played(resume=RESUME)
    try:
        upload(store, user, values)
        upload(store, user, values)  # again: still one copy of everything
        counts = remote_counts(store, user)
        assert counts["users"] == counts["sessions"] == counts["resumes"] == 1
        assert counts["turns"] == len(values["transcript"])
        assert counts["question_records"] == len(values["questions"])

        session = store.select("sessions", user)[0]
        assert session["session_id"] == values["session_id"] and "resume_text" not in session["setup"]
        turns = store.select("turns", user, eq={"session_id": values["session_id"]}, order="turn_id.asc")
        assert [t["text"] for t in turns] == [t["text"] for t in values["transcript"]]
        assert any(t["triage_label"] == "vague_or_shallow" for t in turns)
    finally:
        store.delete_user(user)
    assert all(n == 0 for n in remote_counts(store, user).values())
