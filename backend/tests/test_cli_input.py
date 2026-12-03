"""Reading answers in the terminal: an answer ends with an empty line, and a paste stays one answer."""

from app.cli import CUT_OFF_CHARS, looks_cut_off, read_answer

# The paste from the 3 Dec live run: paragraphs with blank lines between them.
PASTE = [
    "So I'd start by being clear about who this is for.",
    "",
    "When I think about what frustrates them today, it's mostly three things.",
    "",
    "So for the first version, I'd keep it really simple.",
]


def fake_terminal(lines):
    """read_line hands out the lines; more_waiting is true while any are left."""
    queue = list(lines)
    return (lambda prompt="": queue.pop(0)), (lambda: bool(queue)), queue


def test_a_multi_paragraph_paste_is_one_answer():
    read_line, more_waiting, queue = fake_terminal(PASTE + [""])  # then Enter on an empty line
    answer = read_answer("You: ", read_line=read_line, more_waiting=more_waiting, interactive=True)
    assert answer == "\n".join(PASTE)
    assert queue == []  # nothing left over to become the next "answer"


def test_a_typed_answer_ends_with_an_empty_line_and_can_have_several_lines():
    read_line, _, queue = fake_terminal(["First line of my answer.", "Second line.", "", "the next answer"])
    answer = read_answer("You: ", read_line=read_line, more_waiting=lambda: False, interactive=True)
    assert answer == "First line of my answer.\nSecond line."
    assert queue == ["the next answer"]


def test_a_paste_without_a_blank_line_at_the_end_waits_for_the_empty_line():
    read_line, more_waiting, queue = fake_terminal(PASTE + ["", "next"])
    # The paste is waiting; the final empty line is typed after it.
    waiting = len(PASTE)

    def more():
        nonlocal waiting
        waiting -= 1
        return waiting > 0

    answer = read_answer("You: ", read_line=read_line, more_waiting=more, interactive=True)
    assert answer == "\n".join(PASTE) and queue == ["next"]


def test_commands_end_at_once():
    read_line, _, queue = fake_terminal(["/quit", "left alone"])
    assert read_answer("You: ", read_line=read_line, more_waiting=lambda: False, interactive=True) == "/quit"
    assert queue == ["left alone"]


# A sample answer, like the one from session 5e55a0d1 that stopped at "my team".
CUT = ("So this was at Streamly, and it was with one of the sales leads." * 16) + "Now, at that time, my team"


def test_a_long_answer_that_stops_mid_sentence_is_flagged_and_the_rest_can_be_pasted():
    assert len(CUT) >= CUT_OFF_CHARS and looks_cut_off(CUT)
    warnings = []
    read_line, _, _ = fake_terminal([CUT, "", "was already on two client deadlines.", ""])
    answer = read_answer("You: ", read_line=read_line, more_waiting=lambda: False, interactive=True,
                         warn=warnings.append)
    assert len(warnings) == 1 and "stops mid-sentence" in warnings[0]
    assert answer.endswith("my team was already on two client deadlines.")


def test_enter_keeps_a_flagged_answer_as_it_is():
    read_line, _, _ = fake_terminal([CUT, "", ""])
    answer = read_answer("You: ", read_line=read_line, more_waiting=lambda: False, interactive=True,
                         warn=lambda m: None)
    assert answer == CUT


def test_long_answers_that_end_properly_and_short_ones_are_not_flagged():
    assert not looks_cut_off(CUT + " was busy.")
    assert not looks_cut_off("A short answer with no full stop")


def test_a_paste_with_trailing_blank_lines_is_trimmed():
    read_line, more_waiting, _ = fake_terminal(["One paragraph.", "", ""])
    assert read_answer("You: ", read_line=read_line, more_waiting=more_waiting, interactive=True) == "One paragraph."


def test_piped_input_stays_one_line_per_answer():
    read_line, more_waiting, queue = fake_terminal(["first", "second"])
    assert read_answer("You: ", read_line=read_line, more_waiting=more_waiting, interactive=False) == "first"
    assert queue == ["second"]


def test_an_empty_enter_is_still_an_empty_answer():
    read_line, _, _ = fake_terminal([""])
    assert read_answer("You: ", read_line=read_line, more_waiting=lambda: False, interactive=True) == ""
