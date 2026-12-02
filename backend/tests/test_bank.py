"""The question bank file loads and follows its own rules."""

import json

import pytest
from pydantic import ValidationError

from app.planning.bank import BANK_FILE, load_bank
from app.session.setup import RoundType


def test_bank_loads_with_about_40_questions():
    bank = load_bank()
    assert 38 <= len(bank.questions) <= 45


@pytest.mark.parametrize("round_type", list(RoundType))
def test_every_round_type_has_enough_questions_for_the_longest_plan(round_type):
    assert len(load_bank().for_round(round_type)) >= 7


def test_every_question_has_rubric_points_and_follow_ups():
    for q in load_bank().questions:
        assert 3 <= len(q.strong_answer) <= 5, q.id
        assert 2 <= len(q.follow_ups) <= 3, q.id


def test_id_prefix_matches_the_round_type():
    prefixes = {"ps": "product_sense", "ma": "metrics_analytics", "bh": "behavioural",
                "st": "strategy", "ex": "execution"}
    for q in load_bank().questions:
        assert prefixes[q.id[:2]] == q.round_type.value, q.id


def _write(tmp_path, data):
    path = tmp_path / "bank.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_duplicate_ids_fail_loudly(tmp_path):
    data = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    data["questions"].append({**data["questions"][0], "text": "A different question text here?"})
    with pytest.raises(ValidationError, match="duplicate question ids"):
        load_bank(_write(tmp_path, data))


def test_too_few_rubric_points_fail_loudly(tmp_path):
    data = json.loads(BANK_FILE.read_text(encoding="utf-8"))
    data["questions"][0]["strong_answer"] = ["only one point"]
    with pytest.raises(ValidationError):
        load_bank(_write(tmp_path, data))
