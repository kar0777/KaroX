"""Searching in files."""

from __future__ import annotations

import asyncio
import os

import pytest
from tests.tool_search_kit import (
    backend,  # noqa: F401
    call,
)

from karox6.tools.ripgrep import RG_LINES, ripgrep
from karox6.tools.search import GrepTool


def test_grep_grouped_include(ctx, backend):
    (ctx.workspace / "a.py").write_text("no\nHello\nhello\n")
    (ctx.workspace / "b.txt").write_text("hello\n")
    result = call(GrepTool(), ctx, pattern="(?i)hello", include="*.py")
    assert result.content == "a.py\nLine 2: Hello\nLine 3: hello"


def test_grep_invalid(ctx, backend):
    assert call(GrepTool(), ctx, pattern="[").is_error


def test_grep_file(ctx, backend):
    (ctx.workspace / "a.txt").write_text("hello\n")
    assert call(GrepTool(), ctx, pattern="hello", path="a.txt").content == "a.txt\nLine 1: hello"


def test_grep_binary(ctx, backend):
    (ctx.workspace / "binary").write_bytes(b"hello\0world")
    assert call(GrepTool(), ctx, pattern="hello").content == "No matches found."


def test_grep_cap(ctx, backend):
    (ctx.workspace / "a.txt").write_text("hit\n" * 260)
    result = call(GrepTool(), ctx, pattern="hit")
    assert "260 matches" in result.content
    assert "Line 250: hit" in result.content
    assert "Line 251: hit" not in result.content
    spill = list(ctx.spill_dir.glob("*-grep.txt"))
    assert len(spill) == 1
    assert "Line 260: hit" in spill[0].read_text()


def test_grep_empty(ctx, backend):
    (ctx.workspace / "a").write_text("nothing")
    assert call(GrepTool(), ctx, pattern="missing").content == "No matches found."


def test_grep_anchors_match_every_line(ctx, backend):
    """^ and $ hold per line in both backends; the Python one used to prefilter the whole
    file without MULTILINE, so "^two$" found nothing on line 2."""
    for name, newline in (("lf.txt", b"\n"), ("crlf.txt", b"\r\n")):
        (ctx.workspace / name).write_bytes(newline.join([b"one", b"two", b"three two", b""]))
    result = call(GrepTool(), ctx, pattern="^two$")
    assert "lf.txt\nLine 2: two" in result.content
    assert "crlf.txt\nLine 2: two" in result.content
    assert "three" not in result.content
    assert call(GrepTool(), ctx, pattern="two$").content.count("Line 3: three two") == 2


def test_grep_context_windows(ctx, backend):
    (ctx.workspace / "a.txt").write_text("l1\nl2\nhit3\nl4\nl5\nl6\nl7\nhit8\nl9\n")
    result = call(GrepTool(), ctx, pattern="hit", context=1)
    assert result.content == (
        "a.txt\nLine 2- l2\nLine 3: hit3\nLine 4- l4\n--\nLine 7- l7\nLine 8: hit8\nLine 9- l9"
    )
    merged = call(GrepTool(), ctx, pattern="hit", context=3)
    assert "--" not in merged.content
    assert merged.content.count(":") == 2


def test_grep_literal_and_ignore_case(ctx, backend):
    (ctx.workspace / "a.py").write_text("x = f(a)\nX = F(A)\n")
    assert call(GrepTool(), ctx, pattern="f(a)", literal=True).content == "a.py\nLine 1: x = f(a)"
    both = call(GrepTool(), ctx, pattern="f(a)", literal=True, ignore_case=True)
    assert both.content == "a.py\nLine 1: x = f(a)\nLine 2: X = F(A)"


def test_grep_files_and_count_modes(ctx, backend):
    (ctx.workspace / "a.txt").write_text("hit\nhit\n")
    (ctx.workspace / "b.txt").write_text("hit\n")
    (ctx.workspace / "c.txt").write_text("miss\n")
    files = call(GrepTool(), ctx, pattern="hit", output="files").content.splitlines()
    assert sorted(files) == ["a.txt", "b.txt"]
    counts = call(GrepTool(), ctx, pattern="hit", output="count").content
    assert "a.txt: 2" in counts
    assert "b.txt: 1" in counts
    assert "3 matches in 2 files." in counts
    assert call(GrepTool(), ctx, pattern="hit", output="bogus").is_error


def test_grep_context_numbers_lines_like_read(ctx, backend):
    (ctx.workspace / "a.txt").write_bytes(b"alpha\x0cbeta\nneedle\nafter\n")
    result = call(GrepTool(), ctx, pattern="needle", context=1)
    assert result.content == "a.txt\nLine 1- alpha\x0cbeta\nLine 2: needle\nLine 3- after"


def test_python_grep_does_not_hang_on_a_long_line(ctx, monkeypatch):
    import time

    monkeypatch.setenv("KAROX_NO_RG", "1")
    (ctx.workspace / "bundle.min.js").write_text("var a=1;" * 250_000 + "\nfound_here\n")
    started = time.monotonic()
    result = call(GrepTool(), ctx, pattern=".*MissingSymbol")
    assert result.content == "No matches found."
    assert call(GrepTool(), ctx, pattern="found_here").content.endswith("found_here")
    assert time.monotonic() - started < 10


def test_grep_finds_lines_with_unicode_line_separators(ctx, backend):
    # rg's JSON leaves U+2028 / U+0085 unescaped; splitting its output with splitlines()
    # broke the event in two and the match was silently dropped.
    line = "key = 'a\N{LINE SEPARATOR}b\N{NEXT LINE}c'"
    (ctx.workspace / "a.py").write_text(line + "\nother\n", encoding="utf-8")
    result = call(GrepTool(), ctx, pattern="key")
    assert result.content == f"a.py\nLine 1: {line}"


def test_literal_and_ignore_case_are_options_for_ripgrep(ctx, monkeypatch):
    r"""An older ripgrep refuses re.escape's "\ ", and (?i) belongs at the very start."""
    seen = []

    async def rg(_rg, _root, pattern, _include, *flags):
        seen.append((pattern, flags[: -len(RG_LINES)]))
        return "", True

    monkeypatch.setattr("karox6.tools.search.ripgrep", lambda: "rg")
    monkeypatch.setattr("karox6.tools.search.run_rg", rg)
    call(GrepTool(), ctx, pattern="def foo", literal=True, ignore_case=True)
    call(GrepTool(), ctx, pattern="a b")
    assert seen == [("def foo", ("--fixed-strings", "--ignore-case")), ("a b", ())]


def test_a_match_far_into_a_long_line_tells_where(ctx, backend):
    (ctx.workspace / "min.js").write_text("a" * 900 + "needle" + "b" * 9000, encoding="utf-8")
    found = call(GrepTool(), ctx, pattern="needle").content
    assert found == f"min.js\nLine 1: {'a' * 500} (truncated; the match is at column 901)"
    assert call(GrepTool(), ctx, pattern="needle", context=2).content == found


@pytest.mark.skipif(ripgrep() is None, reason="ripgrep not installed")
def test_a_word_in_every_line_of_a_large_log_stops_early(ctx, monkeypatch):
    monkeypatch.setattr("karox6.tools.ripgrep.GREP_OUTPUT_BYTES", 100_000)
    (ctx.workspace / "app.log").write_text("error in line\n" * 50_000, encoding="utf-8")
    found = call(GrepTool(), ctx, pattern="error")
    assert "the search stopped early" in found.content
    assert "Line 250: error in line" in found.content
    assert call(GrepTool(), ctx, pattern="error", output="files").content == "app.log"
    counted = call(GrepTool(), ctx, pattern="error", output="count").content
    assert counted == "app.log: 50000\n\n50000 matches in 1 files."


def test_grep_literal_with_spaces(ctx, backend):
    (ctx.workspace / "a.py").write_text("DEF foo (x)\n", encoding="utf-8")
    found = call(GrepTool(), ctx, pattern="def foo (", literal=True, ignore_case=True)
    assert found.content == "a.py\nLine 1: DEF foo (x)"
    assert "DEF" in call(GrepTool(), ctx, pattern="(?m)^def", ignore_case=True).content


def test_a_large_file_is_searched_with_and_without_ripgrep(ctx, backend):
    """Without ripgrep a file over 4 MB was left out, and the model heard "No matches found."."""
    rows = [f"row {n} {'x' * 80}\r\n" for n in range(60_000)]
    rows[54_321] = "the needle\r\n"
    (ctx.workspace / "big.log").write_bytes("".join(rows).encode() + b"y" * 30_000 + b"\nneedle$")
    assert call(GrepTool(), ctx, pattern="needle$").content == "big.log\nLine 54322: the needle"
    counted = call(GrepTool(), ctx, pattern="needle", output="count").content
    assert counted == "big.log: 2\n\n2 matches in 1 files."
    assert "Line 60002: needle$" in call(GrepTool(), ctx, pattern="needle", literal=True).content


def test_without_ripgrep_what_was_not_searched_is_said(ctx, monkeypatch):
    monkeypatch.setattr("karox6.tools.search.ripgrep", lambda: None)
    monkeypatch.setattr("karox6.tools.globs._git_ls_files", lambda root: None)
    monkeypatch.setattr("karox6.tools.grep_python._MAX_PY_HITS", 300)
    (ctx.workspace / "app.log").write_text("error in line\n" * 5_000, encoding="utf-8")
    assert "the search stopped early" in call(GrepTool(), ctx, pattern="error").content
    counted = call(GrepTool(), ctx, pattern="error", output="count").content
    assert counted == "app.log: 5000\n\n5000 matches in 1 files."
    monkeypatch.setattr("karox6.tools.grep_python.GREP_TIMEOUT_S", -1)
    late = call(GrepTool(), ctx, pattern="error").content
    assert late.startswith("No matches found.")
    assert "Not searched to the end" in late
    assert "app.log" in late


@pytest.mark.parametrize("rg", [True, False])
def test_grep_sees_hidden_files_of_the_project(ctx, monkeypatch, rg):
    if rg and not ripgrep():
        pytest.skip("no ripgrep")
    if not rg:
        monkeypatch.setattr("karox6.tools.search.ripgrep", lambda: None)
    for name in (".github/ci.yml", ".git/x", ".venv/lib.py", "src/a.py"):
        (ctx.workspace / name).parent.mkdir(parents=True, exist_ok=True)
        (ctx.workspace / name).write_text("needle\n")
    found = asyncio.run(GrepTool().run({"pattern": "needle", "output": "files"}, ctx)).content
    assert ".github/ci.yml" in found
    assert "src/a.py" in found
    assert ".git/x" not in found
    assert ".venv" not in found
    args = {"pattern": "needle", "include": "./src/*.py"}
    assert "src/a.py" in asyncio.run(GrepTool().run(args, ctx)).content


@pytest.mark.skipif(not ripgrep(), reason="needs ripgrep")
def test_grep_reads_a_stray_carriage_return(ctx):
    (ctx.workspace / "a").write_bytes(b"BAR\r\r\nx\r\n")
    assert "a" in asyncio.run(GrepTool().run({"pattern": "^$"}, ctx)).content


def test_grep_does_not_follow_links_out_of_the_folder(ctx, backend):
    secret = ctx.workspace.parent / "secret.txt"
    secret.write_text("needle\n")
    try:
        (ctx.workspace / "link.txt").symlink_to(secret)
    except OSError:
        pytest.skip("symlinks need privileges here")
    (ctx.workspace / "own.txt").write_text("needle\n")
    found = call(GrepTool(), ctx, pattern="needle").content
    assert "own.txt" in found
    assert "link.txt" not in found


def test_context_reads_past_the_rest_of_a_large_file(ctx, backend, monkeypatch):
    path = ctx.workspace / "big.log"
    lines = [f"line {n}\r" for n in range(1, 2001)]
    lines[9] = "needle\r"
    lines[10] = "x" * 100_000
    path.write_text("\n".join(lines) + "\n", newline="")
    real, read = type(path).read_bytes, []
    monkeypatch.setattr(type(path), "read_bytes", lambda p: read.append(p) or real(p))
    found = call(GrepTool(), ctx, pattern="needle", context=2).content
    shown = [line[:14] for line in found.splitlines() if line.startswith("Line")]
    assert shown == [
        "Line 8- line 8",
        "Line 9- line 9",
        "Line 10: needl",
        *["Line 11- xxxxx"],
        shown[-1],
    ]
    assert shown[-1].startswith("Line 12- line")
    assert "\r" not in found
    assert backend == "python" or read == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_named_pipe_is_not_waited_for(ctx, monkeypatch):
    monkeypatch.setenv("KAROX_NO_RG", "1")
    os.mkfifo(ctx.workspace / "pipe")
    (ctx.workspace / "a.txt").write_text("needle\n")
    assert "a.txt" in call(GrepTool(), ctx, pattern="needle").content
