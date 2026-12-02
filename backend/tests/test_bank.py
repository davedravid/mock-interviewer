"""The question bank folder loads and follows its own rules."""

import json
import shutil

import pytest
from pydantic import ValidationError

from app.planning.bank import BANK_DIR, BANK_ROUNDS, PREFIXES, load_bank
from app.session.setup import RoundType, SessionSetup

PM_DIR = BANK_DIR / "product_manager"


def pm():
    return load_bank().role("product_manager")


def test_bank_has_about_150_questions_30_per_round():
    role = pm()
    assert 140 <= len(role.questions) <= 160
    for rt in BANK_ROUNDS:
        assert len(role.for_round(rt)) == 30, rt


def test_screening_has_the_four_openers_in_order():
    texts = [q.text for q in pm().for_round(RoundType.SCREENING)]
    assert texts == [
        "Walk me through your background.",
        "Why this company?",
        "Why are you looking to move from your current role?",
        "What are you looking for in your next role?",
    ]
    assert all(3 <= len(q.strong_answer) <= 5 for q in pm().screening_openers)


def test_resume_rubric_covers_the_five_points():
    rubric = " ".join(pm().resume_question.strong_answer).lower()
    for word in ("situation", "own role", "trade-offs", "numbers", "learned"):
        assert word in rubric


def test_every_question_has_rubric_points_and_follow_ups():
    for q in pm().questions:
        assert 3 <= len(q.strong_answer) <= 5, q.id
        assert 2 <= len(q.follow_ups) <= 3, q.id


def test_id_prefix_matches_the_round_type():
    for q in pm().questions:
        assert PREFIXES[q.round_type] == q.id[:2], q.id


# --- roles ------------------------------------------------------------------------------


@pytest.mark.parametrize("text", ["Product Manager", "Senior Product Manager, Payments", "Lead PM", "APM - Growth"])
def test_pm_titles_map_to_product_manager(text):
    assert load_bank().match_role(text) == ("product_manager", None)


def test_unknown_role_uses_product_manager_with_a_note():
    role_id, note = load_bank().match_role("Data Scientist")
    assert role_id == "product_manager"
    assert "Data Scientist" in note and "Product Manager" in note


def _copy_bank(tmp_path):
    folder = tmp_path / "bank"
    shutil.copytree(BANK_DIR, folder)
    return folder


def test_a_new_role_needs_only_new_bank_files(tmp_path):
    folder = _copy_bank(tmp_path)
    designer = folder / "product_designer"
    designer.mkdir()
    role = json.loads((PM_DIR / "role.json").read_text(encoding="utf-8"))
    role.update(role="product_designer", label="Product Designer", titles=["product designer", "ux designer"])
    (designer / "role.json").write_text(json.dumps(role), encoding="utf-8")
    (designer / "behavioural.json").write_text(json.dumps({"questions": [
        {"id": f"bh-{i:02d}", "text": f"Tell me about design project number {i} you led.",
         "strong_answer": ["a", "b", "c"], "follow_ups": ["x", "y"]} for i in range(1, 8)
    ]}), encoding="utf-8")

    bank = load_bank(folder)
    assert bank.match_role("Senior Product Designer") == ("product_designer", None)
    assert bank.match_role("Product Manager") == ("product_manager", None)
    assert len(bank.role("product_designer").for_round(RoundType.BEHAVIOURAL)) == 7
    # "Product Designer" contains no PM title, and the longest title wins.
    assert bank.match_role("UX Designer, Payments")[0] == "product_designer"


def test_setup_maps_the_target_role():
    s = SessionSetup.from_inputs(candidate_name="T", target_role="Data Scientist", company="Acme",
                                 round_type="product_sense", seniority="Senior")
    assert s.role_id == "product_manager" and s.role_note


def test_duplicate_ids_fail_loudly(tmp_path):
    folder = _copy_bank(tmp_path)
    file = folder / "product_manager" / "strategy.json"
    data = json.loads(file.read_text(encoding="utf-8"))
    data["questions"].append({**data["questions"][0], "text": "A different question text here?"})
    file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError, match="duplicate question ids"):
        load_bank(folder)


def test_wrong_prefix_fails_loudly(tmp_path):
    folder = _copy_bank(tmp_path)
    file = folder / "product_manager" / "strategy.json"
    data = json.loads(file.read_text(encoding="utf-8"))
    data["questions"][0]["id"] = "ps-99"
    file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError, match="wrong prefix"):
        load_bank(folder)


def test_too_few_rubric_points_fail_loudly(tmp_path):
    folder = _copy_bank(tmp_path)
    file = folder / "product_manager" / "execution.json"
    data = json.loads(file.read_text(encoding="utf-8"))
    data["questions"][0]["strong_answer"] = ["only one point"]
    file.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_bank(folder)
