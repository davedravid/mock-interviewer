"""SessionSetup and resume loading. No network, no models."""

import pytest
from pydantic import ValidationError

from app.session.setup import RoundType, SessionSetup, load_resume, parse_round_type

BASE = dict(candidate_name="Asha", target_role="Product Manager", company="Acme", round_type="product_sense",
            seniority="PM")


def test_defaults_and_ids():
    s = SessionSetup.from_inputs(**BASE, resume="I led payments at Acme.")
    assert s.length_minutes == 30
    assert s.round_type is RoundType.PRODUCT_SENSE
    assert s.has_resume and s.resume_source == "pasted text"
    assert len(s.session_id) == 36  # a UUID, ready for the Phase 2 tables
    assert s.created_at.tzinfo is not None


def test_missing_resume_still_works():
    s = SessionSetup.from_inputs(**BASE, resume=None)
    assert not s.has_resume
    assert s.resume_source == "none"
    assert "No resume" in s.resume_warning


def test_blank_resume_counts_as_missing():
    assert load_resume("   ").text is None


def test_resume_file_not_found(tmp_path):
    r = load_resume(str(tmp_path / "nope.pdf"))
    assert r.text is None and "not found" in r.warning


def test_resume_from_text_file(tmp_path):
    f = tmp_path / "cv.txt"
    f.write_text("Built an RFQ agent.", encoding="utf-8")
    r = load_resume(str(f))
    assert r.text == "Built an RFQ agent." and r.warning is None


def test_pdf_with_no_text_is_treated_as_missing(tmp_path):
    from pypdf import PdfWriter

    f = tmp_path / "scan.pdf"
    w = PdfWriter()
    w.add_blank_page(width=200, height=200)  # like a scanned page: no text layer
    with open(f, "wb") as fh:
        w.write(fh)
    r = load_resume(str(f))
    assert r.text is None and "no readable text" in r.warning


@pytest.mark.parametrize("raw,expected", [
    ("metrics/analytics", RoundType.METRICS_ANALYTICS),
    ("Product sense", RoundType.PRODUCT_SENSE),
    ("behavioral", RoundType.BEHAVIOURAL),
    ("execution", RoundType.EXECUTION),
])
def test_round_type_aliases(raw, expected):
    assert parse_round_type(raw) is expected


def test_unknown_round_type_is_rejected():
    with pytest.raises(ValidationError):
        SessionSetup.from_inputs(**{**BASE, "round_type": "coding"})


@pytest.mark.parametrize("minutes", [5, 200])
def test_length_out_of_range_is_rejected(minutes):
    with pytest.raises(ValidationError):
        SessionSetup.from_inputs(**BASE, length_minutes=minutes)


def test_empty_company_is_rejected():
    with pytest.raises(ValidationError):
        SessionSetup.from_inputs(**{**BASE, "company": "  "})
