"""Reading answers in the terminal: a pasted answer must stay one answer."""

from app.cli import read_answer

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
    read_line, more_waiting, queue = fake_terminal(PASTE)
    answer = read_answer("You: ", read_line=read_line, more_waiting=more_waiting, interactive=True)
    assert answer == "\n".join(PASTE)
    assert queue == []  # nothing left over to become the next "answer"


def test_a_typed_answer_ends_with_one_enter():
    read_line, _, _ = fake_terminal(["A short typed answer.", "the next answer"])
    answer = read_answer("You: ", read_line=read_line, more_waiting=lambda: False, interactive=True)
    assert answer == "A short typed answer."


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
