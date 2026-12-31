"""Markdown on the screen."""

from __future__ import annotations

from tests.look_kit import GLYPH, plain

from karox6.tui_markdown import Markdown
from karox6.tui_text import Palette, cell_width
from karox6.tui_theme import Theme

ANSWER = """\
## Plan

Use `make test` and **then** *ship* it, see [docs](https://example.test/d).

- first
  - nested
- [x] done

3. third

> quoted

---

```python
def f(x):  # comment
    return "s" + 1
```

| name | n |
|:-----|--:|
| a | 1 |
| long name | 22 |

tail without newline"""


def render(text: str, chunk: int, theme: Theme | None = None, width: int = 80) -> str:
    md = Markdown(Palette(True, theme or Theme("dark", 24)), GLYPH, lambda: width)
    out = "".join(md.feed(text[i : i + chunk]) for i in range(0, len(text), chunk))
    return out + md.flush()


def test_markdown_renders_the_same_however_it_streams() -> None:
    whole = render(ANSWER, len(ANSWER))
    for chunk in (1, 3, 7, 40):
        assert render(ANSWER, chunk) == whole


def test_markdown_formats_blocks_and_inline_marks() -> None:
    lines = plain(render(ANSWER, 5)).splitlines()
    assert lines[0] == "Plan"  # a heading without its # marks
    assert lines[2] == "Use make test and then ship it, see docs (https://example.test/d)."
    assert "• first" in lines
    assert "  • nested" in lines
    assert "• [x] done" in lines
    assert "3. third" in lines
    assert "│ quoted" in lines
    assert "─" * 72 in lines
    assert "```python" in lines
    assert lines.count("```") == 1
    assert '    return "s" + 1' in lines
    table = [ln for ln in lines if "│" in ln and "quoted" not in ln]
    assert table == ["name      │  n", "a         │  1", "long name │ 22"]
    assert "──────────┼───" in lines
    assert lines[-1] == "tail without newline"


def test_markdown_colours_the_parts() -> None:
    out = render(ANSWER, 9)
    dark = Theme("dark", 24)
    assert f"\x1b[{dark.sgr('code')}mmake test\x1b[0m" in out
    assert "\x1b[1mthen\x1b[0m" in out
    assert f"\x1b[{dark.sgr('keyword')}mdef\x1b[0m" in out
    assert f"\x1b[{dark.sgr('comment')}m# comment\x1b[0m" in out
    assert f'\x1b[{dark.sgr("string")}m"s"\x1b[0m' in out
    assert f"\x1b[{dark.sgr('heading')}mPlan\x1b[0m" in out


def test_markdown_without_colours_is_the_text_as_it_came() -> None:
    md = Markdown(Palette(False), GLYPH)
    assert md.feed(ANSWER) == ANSWER
    assert md.flush() == ""


def test_markdown_partial_line_and_narrow_tables() -> None:
    md = Markdown(Palette(True, Theme("mid", 24)), GLYPH, lambda: 30)
    assert md.feed("so **far") == ""
    assert plain(md.partial()) == "so **far"
    assert plain(md.feed("** ok\n")) == "so far ok\n"
    assert md.partial() == ""
    wide = (
        "| "
        + " | ".join(["column"] * 6)
        + " |\n|"
        + "---|" * 6
        + "\n| "
        + " | ".join(["x" * 9] * 6)
        + " |\n"
    )
    out = plain(md.feed(wide) + md.flush())
    assert all(cell_width(line) <= 29 for line in out.splitlines())
    assert "…" not in out
    assert "x" * 9 in out


def test_markdown_tables_wrap_cells_at_widths_50_and_80() -> None:
    table = (
        "| Name | Explanation | State |\n"
        "|---|---|---|\n"
        "| alpha | wrapping keeps every word visible instead of cutting the cell | green |\n"
        "| beta | short | yellow with spaces |\n"
    )
    for width in (50, 80):
        out = plain(render(table, len(table), width=width))
        lines = out.splitlines()
        assert all(cell_width(line) <= width for line in lines)
        assert "…" not in out
        assert any("│" in line for line in lines)  # still a table, not the stacked fallback
        for word in ("wrapping", "every", "visible", "instead", "cutting", "cell"):
            assert word in out
        assert "yellow" in out
        assert "spaces" in out
        # The long explanation makes the first body row continue on further lines:
        # header, rule and two one-line body rows would be four lines in all.
        assert len(lines) > 4


def test_markdown_tables_wrap_long_paths_instead_of_stacking_on_wide_terminals() -> None:
    path = "/very-long-path/segment" * 8 + "/file.txt"
    table = f"| File | Note |\n|---|---|\n| {path} | note |\n"
    out = plain(render(table, len(table), width=100))
    assert "─┼─" in out  # still a table: slashes are valid places to wrap the path
    assert "file.txt" in out
    assert all(cell_width(line) <= 100 for line in out.splitlines())


def test_markdown_tables_keep_inline_styles_when_cells_wrap() -> None:
    theme = Theme("dark", 24)
    table = "| A |\n|---|---|\n| `alphabeta gamma delta epsilon` |\n"
    out = render(table, len(table), theme=theme, width=16)
    code = f"\x1b[{theme.sgr('code')}m"
    body = out.splitlines()[2:]  # after the header and its rule
    assert any(code in line for line in body)
    text = plain(out)
    for word in ("alphabeta", "gamma", "delta", "epsilon"):
        assert word in text
    assert all(cell_width(line) <= 16 for line in text.splitlines())


def test_stacked_tables_respect_width_three_with_wide_characters() -> None:
    table = "| Key | Value |\n|---|---|\n| x | 日本語 |\n"
    out = plain(render(table, len(table), width=3))
    assert "日本語" in "".join(out.split())
    assert all(cell_width(line) <= 3 for line in out.splitlines())


def test_markdown_tables_stack_rows_when_even_one_word_per_column_cannot_fit() -> None:
    table = (
        "| Name | Explanation | State |\n"
        "|---|---|---|\n"
        "| alpha | extraordinarily long explanation keeps every word | green |\n"
    )
    out = plain(render(table, len(table), width=24))
    assert "Name: alpha" in out
    assert "Explanation:" in out
    assert "extraordinarily" in out
    assert "State: green" in out
    assert "…" not in out
    assert all(cell_width(line) <= 24 for line in out.splitlines())
