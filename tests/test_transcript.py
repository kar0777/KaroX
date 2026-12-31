"""The conversation pane: styled runs, wrapping by terminal cells, incremental updates."""

import random
import time

from karox6.tui_runs import _runs, _wrap_complete
from karox6.tui_text import Palette, cell_width
from karox6.tui_transcript import MAX_LOGICAL_LINES, _TranscriptControl


def frame(control, width=40, height=10):
    content = control.create_content(width, height)
    return [content.get_line(i) for i in range(content.line_count)]


def text_of(lines):
    return ["".join(text for _, text in line) for line in lines]


def test_colour_codes_become_styled_runs_not_a_fragment_per_character():
    paint = Palette(True)
    runs = _runs(
        paint("dim", "thinking") + " plain " + paint("red", "x error") + paint("bold", "B")
    )
    assert runs == [("dim", "thinking"), ("", " plain "), ("ansired", "x error"), ("bold", "B")]
    assert _runs("\x1b[1;36m> \x1b[0mhello") == [("ansicyan bold", "> "), ("", "hello")]
    assert _runs("no codes") == [("", "no codes")]
    assert _runs("") == []
    # codes the chat never writes still render (through the full parser), merged into runs
    assert _runs("\x1b[38;5;208morange\x1b[0m") == [("#ff8700", "orange")]


def test_a_style_holds_across_the_lines_of_one_write():
    control = _TranscriptControl()
    control.append(Palette(True)("dim", "first thought\nsecond thought") + "\n")
    lines = frame(control)
    assert lines[0] == [("dim", "first thought")]
    assert lines[1] == [("dim", "second thought")]  # was plain: the code sat on line one


def test_wrapping_counts_terminal_cells():
    # One unbroken word longer than the line still has to be cut, in any script.
    wrapped = _wrap_complete([("", "абвгдежзик")], 4)
    assert text_of(wrapped) == ["абвг", "дежз", "ик"]
    # a wide character never straddles the edge
    wrapped = _wrap_complete([("", "a日本語b")], 4)
    assert text_of(wrapped) == ["a日", "本語", "b"]
    assert text_of(_wrap_complete([("x", "ab"), ("y", "cdef")], 3)) == ["abc", "def"]
    assert _wrap_complete([("x", "ab"), ("y", "cdef")], 3)[0] == [("x", "ab"), ("y", "c")]
    assert _wrap_complete([], 5) == [[]]


def test_wrapping_breaks_at_whitespace_before_it_breaks_words():
    assert text_of(_wrap_complete([("", "слова просто разделяются")], 11)) == [
        "слова",
        "просто",
        "разделяются",
    ]
    assert text_of(_wrap_complete([("", "hello brave world")], 10)) == [
        "hello",
        "brave",
        "world",
    ]
    wrapped = _wrap_complete([("", "あいうえお alpha")], 10)
    assert text_of(wrapped) == ["あいうえお", "alpha"]
    assert text_of(_wrap_complete([("", "🙂🙂 alpha")], 5)) == ["🙂🙂", "alpha"]


def test_wrapping_breaks_long_paths_after_slashes_and_hyphens():
    wrapped = text_of(_wrap_complete([("", "/alpha/beta/gamma")], 8))
    assert wrapped == ["/alpha/", "beta/", "gamma"]
    wrapped = text_of(_wrap_complete([("", "very-long-file-name")], 8))
    assert wrapped == ["very-", "long-", "file-", "name"]


def test_wrapping_keeps_list_and_quote_indentation():
    assert text_of(_wrap_complete([("", "- alpha beta cat")], 11)) == [
        "- alpha",
        "  beta cat",
    ]
    assert text_of(_wrap_complete([("", "1. alpha beta cat")], 11)) == [
        "1. alpha",
        "   beta cat",
    ]
    assert text_of(_wrap_complete([("", "│ quoted words here")], 13)) == [
        "│ quoted",
        "│ words here",
    ]
    assert text_of(_wrap_complete([("", "    indented words wrap")], 14)) == [
        "    indented",
        "    words wrap",
    ]


def test_a_long_word_after_a_list_or_quote_marker_starts_beside_the_marker():
    assert text_of(_wrap_complete([("", "- abcdefghij")], 8)) == [
        "- abcdef",
        "  ghij",
    ]

    quoted = text_of(_wrap_complete([("", "│ https://very/long/url")], 20))
    assert quoted[0].startswith("│ ")
    assert len(quoted[0]) > 2  # not an orphan bar on a row of its own
    assert all(cell_width(row) <= 20 for row in quoted)


def test_a_long_word_after_a_task_or_numbered_marker_starts_beside_it():
    task_tail = ["      cd", "      ef", "      gh", "      ij"]
    for marker in ("- [ ]", "- [x]", "* [ ]"):
        rows = text_of(_wrap_complete([("", f"{marker} abcdefghij")], 8))
        assert rows == [f"{marker} ab", *task_tail]
    assert text_of(_wrap_complete([("", "1. abcdefghij")], 8)) == [
        "1. abcde",
        "   fghij",
    ]


def test_wide_characters_never_straddle_the_edge_beside_an_indent():
    for width in (1, 2, 3):
        rows = text_of(_wrap_complete([("", "  日本語")], width))
        assert rows == ["日", "本", "語"]
        # one wide pair may not fit width 1
        assert all(cell_width(row) <= max(width, 2) for row in rows)

    narrowest = text_of(_wrap_complete([("", "-日 abc-    日本")], 1))
    assert narrowest == ["-", "日", "a", "b", "c", "-", "日", "本"]
    assert all(cell_width(row) <= 2 for row in narrowest)  # punctuation fragments are not markers


def test_tabs_expand_to_stops_of_four_across_writes():
    control = _TranscriptControl()
    control.append("a\tb")
    control.append("\tc\n")
    control.append("\tindented\n")
    assert text_of(frame(control))[:2] == ["a   b   c", "    indented"]


def test_streaming_into_a_line_equals_wrapping_it_at_once():
    rng = random.Random(7)
    paint = Palette(True)
    pieces = []
    alphabet = ["word ", "слово ", "日本", "🙂", "x" * 37, "\n", "\t", "ab\ncd", " "]
    for _ in range(600):
        piece = rng.choice(alphabet)
        if rng.random() < 0.3:
            piece = paint(rng.choice(["dim", "red", "green", "bold"]), piece)
        pieces.append(piece)
    for width in (7, 20, 53):
        live = _TranscriptControl()
        for piece in pieces:
            live.append(piece)
            if rng.random() < 0.5:
                frame(live, width)  # a frame between writes, as while a reply streams
        whole = _TranscriptControl()
        whole.append("".join(pieces))
        assert frame(live, width) == frame(whole, width)
        # and after a resize both re-wrap to the same lines
        assert frame(live, width + 5) == frame(whole, width + 5)


def test_a_long_streamed_paragraph_costs_its_new_text_not_its_length():
    control = _TranscriptControl()
    paint = Palette(True)
    started = time.perf_counter()
    for _ in range(3000):  # 30,000 characters in one unbroken line, a frame per piece
        control.append(paint("dim", "word word "))
        control.create_content(100, 30)
    elapsed = time.perf_counter() - started
    assert control.total_visual_lines == 300
    assert elapsed < 2.0  # was ~30 s: every piece re-parsed and re-wrapped the whole line


def test_a_resize_of_a_full_transcript_is_batched_and_cached(monkeypatch):
    import karox6.tui_wrap as wrap_module

    control = _TranscriptControl()
    for _ in range(MAX_LOGICAL_LINES):
        control.append("x" * 70 + "\n")
    control.create_content(80, 20)

    real_cell_width = wrap_module.cell_width
    calls = 0

    def counting_cell_width(text):
        nonlocal calls
        calls += 1
        return real_cell_width(text)

    monkeypatch.setattr(wrap_module, "cell_width", counting_cell_width)
    control.create_content(30, 20)
    assert control.total_visual_lines > MAX_LOGICAL_LINES  # the lines really re-wrap
    assert calls < MAX_LOGICAL_LINES * 10  # words, not every character, are measured

    calls = 0
    control.create_content(80, 20)
    assert calls < 1000  # the (line, width) wrap already exists


def test_the_live_line_is_wrapped_incrementally_as_it_grows(monkeypatch):
    from karox6.tui_wrap import WordWrapper

    base = "word " * 500
    control = _TranscriptControl()
    control.set_live(base)
    control.create_content(100, 20)

    real_feed = WordWrapper.feed
    fed = 0

    def counting_feed(self, runs):
        nonlocal fed
        fed += sum(len(text) for _style, text in runs)
        return real_feed(self, runs)

    monkeypatch.setattr(WordWrapper, "feed", counting_feed)
    for n in range(100):
        control.set_live(base + "x" * n)
        control.create_content(100, 20)
    assert fed < 1000  # not 100 x the whole 2500-character line


def test_the_live_line_rewraps_when_the_style_of_its_prefix_changes():
    control = _TranscriptControl()
    control.set_live("hello")
    control.create_content(40, 20)
    control.set_live("\x1b[1mhello\x1b[0m world")
    assert control.create_content(40, 20).get_line(1) == [("bold", "hello"), ("", " world")]


def test_old_lines_are_dropped_past_the_cap_and_the_view_stays_consistent():
    control = _TranscriptControl()
    for i in range(MAX_LOGICAL_LINES + 10):
        control.append(f"line {i}\n")
    lines = text_of(frame(control, 30, 5))
    assert len(lines) <= MAX_LOGICAL_LINES
    assert lines[-1] == f"line {MAX_LOGICAL_LINES + 9}"
    assert lines[0] != "line 0"
    control.append("tail")
    assert text_of(frame(control, 30, 5))[-1] == "tail"


def test_a_resize_keeps_the_text_at_the_top_of_a_scrolled_up_view():
    control = _TranscriptControl()
    for n in range(200):
        control.append(f"line {n:03d} " + "word " * (n % 7 * 6) + "\n")
    frame(control, width=80, height=10)
    control.scroll_by(-120)  # reading somewhere in the middle
    top = text_of(frame(control, width=80, height=10))[control.scroll_top]
    assert top.startswith("line ")
    for width in (40, 120, 23, 80):
        rows = text_of(frame(control, width=width, height=10))
        assert rows[control.scroll_top].startswith(top[:8]), (width, top)
    assert not control.follow
