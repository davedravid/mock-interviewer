"""Speech to text for the voice page: Whisper first, the browser's text as fallback (app/web/stt.py)."""

from app.models import TranscribeError
from app.web import stt


def test_a_normal_answer_uses_whisper():
    r = stt.answer_text(b"a", "a.wav", "we launched in two cities", 4000,
                        whisper=lambda *a, **k: "We launched in two cities first.")
    assert (r.text, r.source, r.fallback) == ("We launched in two cities first.", "whisper", None)


def test_known_invented_phrases_and_loops_are_caught():
    assert stt.suspect("Thank you for watching!", "", 3000) == "invented"
    assert stt.suspect("Please subscribe to the channel", "", 3000) == "invented"
    assert stt.suspect("so the so the so the so the so the", "", 9000) == "invented"
    # far more words than the seconds of sound allow
    assert stt.suspect(" ".join(["word"] * 40 + ["end"]), "", 1000) == "invented"


def test_text_that_shares_nothing_with_the_browser_is_a_mismatch():
    assert stt.suspect("the weather in paris is lovely today", "we cut scope to hit the launch date", 4000) == "mismatch"
    # a few misheard words are fine
    assert stt.suspect("We cut scope to hit the launch date.", "we cut scope to hit the lunch date", 4000) is None
    # too little browser text to compare: trust Whisper
    assert stt.suspect("We cut scope.", "we", 2000) is None


def test_silence_skips_whisper_and_errors_fall_back():
    called = []
    r = stt.answer_text(b"a", "a.wav", "", 100, whisper=lambda *a, **k: called.append(1) or "x")
    assert r.fallback == "silence" and not called and r.source == "none"

    def limit(*a, **k):
        raise TranscribeError("groq:whisper answered 429")

    r = stt.answer_text(b"a", "a.wav", "I led it", 3000, whisper=limit)
    assert (r.text, r.source, r.fallback) == ("I led it", "browser", "limit")
    assert r.message()["reason"] == stt.REASONS["limit"]


def test_the_word_list_is_short_and_has_the_company_role_and_resume_names():
    setup = {"company": "Razorpay", "target_role": "Product Manager",
             "resume_text": "Streamly Rooms launch. Built Streamly Rooms with white labelling. Led Streamly Live. Kafka and Kafka."}
    words = stt.vocabulary(setup)
    assert words.startswith("Razorpay, Product Manager")
    assert "Streamly" in words and "A/B testing" in words
    assert len(words.split()) <= stt.MAX_PROMPT_WORDS
    assert stt.vocabulary(None).startswith("A/B testing")
