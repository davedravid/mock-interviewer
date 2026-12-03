"""Step 3.2 part 1: the human calibration kit. Fakes only, costs nothing."""

import csv
import io
import re
from pathlib import Path

import pytest

from app import cli
from app.calibration.kit import (
    ANSWER_COLUMNS, SHEET_COLUMNS, KitError, bank_texts, export, import_sheet, load, parse_sheet, pick,
    real_items, save, status,
)
from app.calibration.synthetic import SYNTHETIC
from app.memory.memory import load_session
from app.storage.sessions import delete_my_data, remote_counts
from tests.test_grading import NAME, seeded, values
from tests.test_memory import Store
from tests.test_storage import ME, OTHER

BANK = bank_texts()


def session():
    v = values()
    store = seeded(v)
    return store, load_session(store, ME, v["session_id"])


def built(tmp_path):
    store, s = session()
    items = pick([s], BANK)
    save(store, ME, items)
    export(items, tmp_path)
    return store, items


def read_csv(path):
    return list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))))


def sheet(tmp_path, rows, name="scores.csv", header=SHEET_COLUMNS, delimiter=",", encoding="utf-8-sig"):
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=delimiter, lineterminator="\n")
    w.writerow(header)
    w.writerows(rows)
    path = tmp_path / name
    path.write_bytes(buf.getvalue().encode(encoding))
    return path


def filled(items, judge="Asha", score="3"):
    return [[judge if i == 0 else "", it["answer_id"], score, score, score, score, score, ""]
            for i, it in enumerate(items)]


# --- picking ---------------------------------------------------------------------------------------


def test_every_answered_question_is_picked_with_its_follow_ups_and_no_name():
    _, s = session()
    real = real_items([s])
    assert [r["question_id"] for r in real] == ["bh-01", "ma-01"]  # the skipped bh-02 is left out
    bh = real[0]
    assert bh["turn_ids"] == ["t002", "t004"] and not bh["synthetic"]
    assert bh["answer_text"].startswith("Candidate: Hi, I am the candidate. We launched Streamly Rooms")
    assert "\n\nInterviewer: What did you personally decide?\n\nCandidate: I decided" in bh["answer_text"]
    assert "Priya" not in bh["answer_text"] and "Menon" not in bh["answer_text"]
    assert bh["question"] == "Tell me about a launch you led."  # the bank text, never the lead-in


def test_practice_tests_are_included():
    v = values(practice_test=True)
    store = seeded(v)
    assert len(real_items([load_session(store, ME, v["session_id"])])) == 2


def test_synthetic_answers_fill_up_to_twenty_and_the_order_is_fixed():
    _, s = session()
    nine = [s] * 5  # 10 real answers
    items = pick(nine, BANK)
    assert len(items) == 20 and sum(it["synthetic"] for it in items) == 10
    assert [it["answer_id"] for it in items] == [f"A{i:02d}" for i in range(1, 21)]
    assert [it["answer_text"] for it in pick(nine, BANK)] == [it["answer_text"] for it in items]  # same seed
    # shuffled: the synthetic ones are not all at the end
    assert any(it["synthetic"] for it in items[:10]) and any(not it["synthetic"] for it in items[10:])


def test_synthetic_answers_cover_every_level_and_use_real_bank_questions():
    assert {s["level"] for s in SYNTHETIC} == {"vague", "all_we", "no_numbers", "strong", "wandering", "middling"}
    assert all(s["question_id"] in BANK for s in SYNTHETIC)
    resume_words = ("Streamly", "Learnly", "Fitloop", "Codecamp", "Priya")
    assert not any(w in t for s in SYNTHETIC for _, t in s["turns"] for w in resume_words)


# --- what judges get -------------------------------------------------------------------------------


def test_the_answers_file_shows_only_id_question_and_answer(tmp_path):
    _, items = built(tmp_path)
    rows = read_csv(tmp_path / "answers.csv")
    assert list(rows[0]) == ANSWER_COLUMNS and len(rows) == len(items)
    every = (tmp_path / "answers.csv").read_text(encoding="utf-8-sig") + (tmp_path / "answers.md").read_text(
        encoding="utf-8")
    for leak in ("synthetic", "all_we", "no_numbers", "middling", "wandering", "Priya", "Menon", "t002"):
        assert leak not in every.lower() if leak.islower() else leak not in every, leak
    assert not re.search(r"[1-5] of 5|low confidence|verified", every)  # no grader scores
    assert rows[0]["answer"] == items[0]["answer_text"]  # multi-line answers survive the CSV


def test_one_blank_sheet_per_judge(tmp_path):
    _, items = built(tmp_path)
    for n in (1, 2, 3):
        rows = read_csv(tmp_path / f"scores_judge{n}.csv")
        assert list(rows[0]) == SHEET_COLUMNS
        assert [r["answer_id"] for r in rows] == [it["answer_id"] for it in items]
        assert all(not r[c] for r in rows for c in SHEET_COLUMNS if c != "answer_id")


# --- importing sheets ------------------------------------------------------------------------------


def test_a_filled_sheet_is_imported_and_reimporting_replaces_it(tmp_path):
    store, items = built(tmp_path)
    done = import_sheet(store, ME, sheet(tmp_path, filled(items)))
    assert done == {"judge": "Asha", "scored": len(items), "blank": [], "total": len(items)}
    import_sheet(store, ME, sheet(tmp_path, filled(items, score="4")))
    rows = store.select("human_scores", ME)
    assert len(rows) == len(items) and {r["depth"] for r in rows} == {4}


def test_blank_rows_are_reported_not_saved(tmp_path):
    store, items = built(tmp_path)
    rows = filled(items)
    rows[1][2:7] = ["", "", "", "", ""]
    done = import_sheet(store, ME, sheet(tmp_path, rows))
    assert done["scored"] == len(items) - 1 and done["blank"] == [items[1]["answer_id"]]


@pytest.mark.parametrize("change,message", [
    (lambda r: r[0].__setitem__(3, "6"), "depth '6'"),
    (lambda r: r[0].__setitem__(3, "3.5"), "depth '3.5'"),
    (lambda r: r[0].__setitem__(3, "good"), "depth 'good'"),
    (lambda r: r[0].__setitem__(4, ""), "impact is empty"),
    (lambda r: r[0].__setitem__(1, "A99"), "unknown answer id 'A99'"),
    (lambda r: r[1].__setitem__(1, r[0][1]), "appears twice"),
    (lambda r: r[1].__setitem__(0, "Ravi"), "more than one judge name"),
])
def test_a_bad_sheet_is_refused_whole_with_the_reason(tmp_path, change, message):
    store, items = built(tmp_path)
    rows = filled(items)
    change(rows)
    with pytest.raises(KitError, match=re.escape(message)):
        import_sheet(store, ME, sheet(tmp_path, rows))
    assert store.select("human_scores", ME) == []


def test_a_sheet_needs_a_name_and_its_columns(tmp_path):
    store, items = built(tmp_path)
    with pytest.raises(KitError, match="write your name"):
        import_sheet(store, ME, sheet(tmp_path, filled(items, judge="")))
    assert import_sheet(store, ME, sheet(tmp_path, filled(items, judge="")), judge="Ravi")["judge"] == "Ravi"
    with pytest.raises(KitError, match="missing columns depth"):
        import_sheet(store, ME, sheet(tmp_path, [], header=["judge_name", "answer_id", "structure"]))


def test_excel_style_files_are_read(tmp_path):
    """Semicolons (Excel in some countries), old Windows encoding, lower case ids and "4.0" all work."""
    store, items = built(tmp_path)
    rows = filled(items, judge="José", score="4.0")
    rows[0][1] = rows[0][1].lower()
    path = sheet(tmp_path, rows, delimiter=";", encoding="cp1252")
    assert import_sheet(store, ME, path)["scored"] == len(items)
    assert {r["judge"] for r in store.select("human_scores", ME)} == {"José"}


def test_rebuilding_is_refused_once_judges_have_scored(tmp_path):
    store, items = built(tmp_path)
    import_sheet(store, ME, sheet(tmp_path, filled(items)))
    with pytest.raises(KitError, match="already scored"):
        save(store, ME, items)
    save(store, ME, items, force=True)
    assert store.select("human_scores", ME) == [] and len(load(store, ME)) == len(items)


def test_status_counts_each_judge(tmp_path):
    store, items = built(tmp_path)
    rows = filled(items)
    rows[0][2:7] = [""] * 5
    import_sheet(store, ME, sheet(tmp_path, rows))
    st = status(store, ME)
    assert st["answers"] == len(items) and st["real"] == 2
    assert st["judges"]["Asha"] == {"scored": len(items) - 1, "missing": [items[0]["answer_id"]]}


def test_delete_my_data_removes_the_set_and_the_scores(tmp_path):
    store, items = built(tmp_path)
    import_sheet(store, ME, sheet(tmp_path, filled(items)))
    store.upsert("users", [{"user_id": OTHER}])
    store.upsert("calibration_answers", [{"user_id": OTHER, "answer_id": "A01", "question": "q", "answer_text": "a",
                                          "synthetic": False}])
    delete_my_data(store, ME, tmp_path / "none", tmp_path / "none.sqlite")
    counts = remote_counts(store, ME)
    assert counts["calibration_answers"] == 0 and counts["human_scores"] == 0
    assert remote_counts(store, OTHER)["calibration_answers"] == 1


def test_the_migration_cascades_from_users_and_keeps_the_key_hidden_in_its_own_column():
    sql = (Path(__file__).resolve().parents[2] / "supabase" / "migrations" / "20261203170000_calibration.sql").read_text()
    assert "user_id     uuid not null references public.users (user_id) on delete cascade" in sql
    assert "references public.calibration_answers (user_id, answer_id) on delete cascade" in sql
    assert "array['calibration_answers', 'human_scores']" in sql


# --- the CLI ----------------------------------------------------------------------------------------


def test_build_import_and_status_commands(monkeypatch, tmp_path, capsys):
    store, _ = session()
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    assert cli.main(["calibration", "build", "--folder", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "13 answers, 2 of yours from 1 session(s) and 11 written" in out
    assert "answers.csv" in out and "scores_judge3.csv" in out
    items = load(store, ME)
    path = sheet(tmp_path, filled(items))
    assert cli.main(["calibration", "import", str(path)]) == 0
    assert "Asha scored 13 of 13 answers. All done." in capsys.readouterr().out
    assert cli.main(["calibration", "status"]) == 0
    assert "Asha: 13 of 13 scored" in capsys.readouterr().out
    assert cli.main(["calibration", "build", "--folder", str(tmp_path)]) == 2  # scored, so no rebuild
    assert "already scored" in capsys.readouterr().out
    (tmp_path / "answers.csv").unlink()
    assert cli.main(["calibration", "export", "--folder", str(tmp_path)]) == 0  # same set, files again
    assert [r["answer_id"] for r in read_csv(tmp_path / "answers.csv")] == [it["answer_id"] for it in items]


def test_a_bad_sheet_in_the_cli_says_why_and_imports_nothing(monkeypatch, tmp_path, capsys):
    store, items = built(tmp_path)
    monkeypatch.setattr(cli, "_store_and_user", lambda: (store, ME))
    rows = filled(items)
    rows[2][5] = "7"
    assert cli.main(["calibration", "import", str(sheet(tmp_path, rows))]) == 2
    out = capsys.readouterr().out
    assert "nothing imported, fix these first" in out and "ownership '7'" in out
    assert store.select("human_scores", ME) == []
