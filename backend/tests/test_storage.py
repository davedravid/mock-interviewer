"""Saving sessions, with a fake Supabase. Costs nothing and needs no network."""

import json
import uuid

import httpx
import pytest

from app import cli
from app.interview import transcript as transcript_mod
from app.storage.rows import clean_setup, resume_row, session_row, turn_rows
from app.storage.sessions import SessionSaver, delete_my_data, remote_counts, sync_unsynced, unsynced, upload
from app.storage.supabase_store import KEYS, TABLES, StoreError, SupabaseStore
from test_interview_graph import Session, make_setup

ME = str(uuid.uuid4())
OTHER = str(uuid.uuid4())
RESUME = "## Product Manager | Streamly - Jan 2024 - Present\n- Launched Streamly Rooms for 4 enterprise clients\n"


class FakeStore:
    """Tables in memory, keyed like the real ones. delete_user cascades like the foreign keys do."""

    def __init__(self):
        self.tables = {t: {} for t in TABLES}
        self.down = False
        self.calls = 0

    def _check(self):
        self.calls += 1
        if self.down:
            raise StoreError("cannot reach Supabase (ConnectError)")

    def upsert(self, table, rows):
        self._check()
        for r in rows:
            assert r.get("user_id"), f"{table} row without user_id"
            key = tuple(r[k] for k in KEYS[table])
            self.tables[table][key] = {**self.tables[table].get(key, {}), **r}

    def select(self, table, user_id, *, eq=None, order=None, limit=None):
        self._check()
        rows = [r for r in self.tables[table].values() if r["user_id"] == user_id
                and all(str(r.get(k)) == str(v) for k, v in (eq or {}).items())]
        return rows[:limit] if limit else rows

    def count(self, table, user_id):
        return len(self.select(table, user_id))

    def delete_user(self, user_id):
        self._check()
        for table in self.tables.values():
            for key in [k for k, r in table.items() if r["user_id"] == user_id]:
                del table[key]


def played(session_id=None, resume=None, answers=("A thin answer.", "A full answer.")):
    """Graph state after a short scripted session (fake models)."""
    setup = make_setup(session_id=session_id or str(uuid.uuid4()), resume_text=resume,
                       resume_source="C:\\Users\\someone\\cv.pdf" if resume else "none")
    s = Session(["vague_or_shallow", "complete"], setup=setup)
    for a in answers:
        s.say(a)
    return dict(s.values)


def sizes(store, user_id=ME):
    return {t: len(store.select(t, user_id)) for t in TABLES}


# --- rows -----------------------------------------------------------------------------------


def test_rows_carry_user_id_and_keep_the_resume_text_out_of_the_session():
    values = played(resume=RESUME)
    row = session_row(ME, values, None)
    assert row["user_id"] == ME and "resume_text" not in row["setup"]
    assert row["setup"]["resume_source"] == "cv.pdf"  # no folder names from the computer
    assert all(t["user_id"] == ME for t in turn_rows(ME, values))
    answer = [t for t in turn_rows(ME, values) if t["speaker"] == "candidate"][0]
    assert answer["triage_label"] == "vague_or_shallow" and answer["triage_by"]


def test_the_same_resume_always_gets_the_same_id_and_its_bullets():
    a, b = resume_row(ME, {"resume_text": RESUME}), resume_row(ME, {"resume_text": RESUME})
    assert a["resume_id"] == b["resume_id"]
    assert resume_row(OTHER, {"resume_text": RESUME})["resume_id"] != a["resume_id"]
    assert any("Streamly Rooms" in x["text"] for x in a["bullets"])
    assert resume_row(ME, {"resume_text": "  "}) is None


def test_clean_setup_keeps_pasted_text_label():
    assert clean_setup({"resume_text": "x", "resume_source": "pasted text"}) == {"resume_source": "pasted text"}


# --- upserts never duplicate ------------------------------------------------------------------


def test_saving_the_same_session_again_does_not_duplicate_rows():
    store, values = FakeStore(), played(resume=RESUME)
    upload(store, ME, values)
    first = sizes(store)
    upload(store, ME, values)
    upload(store, ME, values)
    assert sizes(store) == first
    assert first["turns"] == len(values["transcript"])
    assert first["sessions"] == first["users"] == first["resumes"] == 1
    assert first["question_records"] == len(values["questions"])


def test_saving_after_more_turns_adds_only_the_new_turns():
    store, sid = FakeStore(), str(uuid.uuid4())
    upload(store, ME, played(sid, answers=("A thin answer.",)))
    before = sizes(store)["turns"]
    later = played(sid)
    upload(store, ME, later)
    assert sizes(store)["turns"] == len(later["transcript"]) > before


# --- saving during the interview, offline and sync ----------------------------------------------


def test_saver_writes_supabase_and_a_synced_local_copy(tmp_path):
    store = FakeStore()
    saver = SessionSaver(lambda: store, ME, tmp_path, warn=pytest.fail)
    path, synced = saver.save(played())
    assert synced and json.loads(path.read_text(encoding="utf-8"))["synced"] is True
    assert sizes(store)["sessions"] == 1


def test_offline_keeps_the_local_copy_warns_once_then_sync_uploads_it(tmp_path):
    store, warnings = FakeStore(), []
    store.down = True
    saver = SessionSaver(lambda: store, ME, tmp_path, warn=warnings.append)
    sid = str(uuid.uuid4())
    path, synced = saver.save(played(sid, answers=("A thin answer.",)))
    calls = store.calls
    saver.save(played(sid))  # later turns: no more tries, so a paused project never slows the interview
    assert not synced and store.calls == calls
    assert len(warnings) == 1 and "unreachable" in warnings[0] and "app.cli sync" in warnings[0]
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["synced"] is False and len(doc["transcript"]) > 3  # nothing lost
    assert unsynced(tmp_path) == [path]

    done, error = sync_unsynced(store, ME, tmp_path)  # still down
    assert done == [] and "cannot reach Supabase" in error

    store.down = False
    done, error = sync_unsynced(store, ME, tmp_path)
    assert done == [sid] and error is None
    assert sizes(store)["turns"] == len(doc["transcript"])
    assert json.loads(path.read_text(encoding="utf-8"))["synced"] is True
    assert sync_unsynced(store, ME, tmp_path) == ([], None)  # a second sync does nothing
    upload(store, ME, played(sid))
    assert sizes(store)["sessions"] == 1


def test_sync_uses_the_full_saved_state_so_the_resume_is_uploaded_too(tmp_path):
    store = FakeStore()
    store.down = True
    sid = str(uuid.uuid4())
    full = played(sid, resume=RESUME)
    SessionSaver(lambda: store, ME, tmp_path, warn=lambda m: None).save(full)
    assert "resume_text" not in json.loads((tmp_path / f"{sid}.json").read_text(encoding="utf-8"))["setup"]
    store.down = False
    sync_unsynced(store, ME, tmp_path, load_values=lambda s: full if s == sid else None)
    assert sizes(store)["resumes"] == 1
    assert store.select("sessions", ME)[0]["resume_id"] == store.select("resumes", ME)[0]["resume_id"]


def test_the_final_save_tries_supabase_again(tmp_path):
    store = FakeStore()
    store.down = True
    saver = SessionSaver(lambda: store, ME, tmp_path, warn=lambda m: None)
    values = played()
    saver.save(values)
    store.down = False
    _, synced = saver.save(values, final=True)
    assert synced and sizes(store)["sessions"] == 1


def test_older_local_copies_without_the_flag_count_as_unsynced(tmp_path):
    (tmp_path / "old.json").write_text(json.dumps({"session_id": "old"}), encoding="utf-8")
    assert [p.name for p in unsynced(tmp_path)] == ["old.json"]


# --- delete my data ------------------------------------------------------------------------------


def test_delete_my_data_removes_only_my_rows_and_my_local_files(tmp_path):
    store = FakeStore()
    upload(store, ME, played(resume=RESUME))
    upload(store, OTHER, played())
    transcripts, db = tmp_path / "transcripts", tmp_path / "sessions.sqlite"
    transcripts.mkdir()
    (transcripts / "a.json").write_text("{}", encoding="utf-8")
    db.write_text("x")
    removed = delete_my_data(store, ME, transcripts, db)
    assert len(removed) == 2 and not db.exists() and not list(transcripts.glob("*.json"))
    assert all(n == 0 for n in remote_counts(store, ME).values())
    assert sizes(store, OTHER)["sessions"] == 1 and sizes(store, OTHER)["turns"] > 0


def test_delete_my_data_touches_nothing_local_when_supabase_fails(tmp_path):
    store = FakeStore()
    store.down = True
    db = tmp_path / "sessions.sqlite"
    db.write_text("x")
    with pytest.raises(StoreError):
        delete_my_data(store, ME, tmp_path, db)
    assert db.exists()


@pytest.fixture
def cli_store(tmp_path, monkeypatch):
    store = FakeStore()
    upload(store, ME, played())
    folder = tmp_path / "transcripts"
    folder.mkdir()
    (folder / "x.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    monkeypatch.setattr(cli, "SESSIONS_DB", tmp_path / "sessions.sqlite")
    monkeypatch.setattr(transcript_mod, "TRANSCRIPT_DIR", folder)
    return store, folder


def test_delete_command_asks_first_and_keeps_everything_without_the_word_delete(cli_store, capsys):
    store, folder = cli_store
    assert cli.cmd_delete_my_data(None, read_line=lambda p: "yes") == 0
    assert "Nothing was deleted" in capsys.readouterr().out
    assert sizes(store)["sessions"] == 1 and (folder / "x.json").exists()


def test_delete_command_deletes_after_typing_delete(cli_store, capsys):
    store, folder = cli_store
    assert cli.cmd_delete_my_data(None, read_line=lambda p: "delete") == 0
    out = capsys.readouterr().out
    assert "1 sessions" in out and "Deleted your rows" in out
    assert all(n == 0 for n in sizes(store).values()) and not (folder / "x.json").exists()


# --- the real store, with a fake network ---------------------------------------------------------

KEY = "fake-test-key-never-print-me"


def store_with(handler):
    return SupabaseStore("https://example.supabase.co", KEY, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_upsert_uses_the_table_key_and_merges_duplicates():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(201)

    store_with(handler).upsert("turns", [{"session_id": "s", "turn_id": "t001", "user_id": ME}])
    r = seen[0]
    assert r.url.params["on_conflict"] == "session_id,turn_id"
    assert "resolution=merge-duplicates" in r.headers["prefer"]
    assert r.headers["apikey"] == KEY  # the key travels only in this header


def test_every_read_and_delete_filters_by_user_id():
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(200, json=[], headers={"content-range": "*/3"})

    s = store_with(handler)
    s.select("sessions", ME, eq={"session_id": "abc"})
    assert s.count("turns", ME) == 3
    s.delete_user(ME)
    assert all(r.url.params["user_id"] == f"eq.{ME}" for r in seen)
    with pytest.raises(StoreError, match="no user_id"):
        s.upsert("sessions", [{"session_id": "x"}])


@pytest.mark.parametrize("handler", [
    lambda r: httpx.Response(401, json={"message": "Invalid API key"}),
    lambda r: (_ for _ in ()).throw(httpx.ConnectError(f"failed with apikey {KEY}")),
])
def test_errors_never_contain_the_key(handler):
    s = store_with(handler)
    with pytest.raises(StoreError) as exc:
        s.select("sessions", ME)
    assert KEY not in str(exc.value) and KEY not in repr(s)
