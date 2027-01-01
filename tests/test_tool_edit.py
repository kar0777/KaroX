"""Editing files."""

from __future__ import annotations

import asyncio
import os
import time

import pytest
from tests.finalcheck_kit import git
from tests.tool_fs_kit import call, edit, read

from karox6.tools.edit import EditTool
from karox6.tools.files import FileTracker
from karox6.tools.fs import ReadTool, WriteTool


def test_edit_exact(ctx):
    path = ctx.workspace / "file"
    path.write_text("one\ntwo\n")
    read(ctx)
    assert not edit(ctx, "one", "changed").is_error
    assert path.read_text() == "changed\ntwo\n"


def test_multiple(ctx):
    (ctx.workspace / "file").write_text("x\ny\nx\n")
    read(ctx)
    result = edit(ctx, "x", "z")
    assert result.is_error
    assert "lines 1, 3" in result.content


def test_replace_all(ctx):
    path = ctx.workspace / "file"
    path.write_text("x\nx\n")
    read(ctx)
    assert not edit(ctx, "x", "z", replace_all=True).is_error
    assert path.read_text() == "z\nz\n"


def test_not_found_hint(ctx):
    (ctx.workspace / "file").write_text("first\nsecond\n")
    read(ctx)
    assert "first line occurs at line(s) 1" in edit(ctx, "first\nwrong", "x").content


@pytest.mark.parametrize(("old", "new", "message"), [("a", "a", "identical"), ("", "x", "empty")])
def test_invalid_edit(ctx, old, new, message):
    (ctx.workspace / "file").write_text("a")
    assert message in edit(ctx, old, new).content


def test_edit_unread_exact_match(ctx):
    path = ctx.workspace / "file"
    path.write_text("a\nb\n")  # seen through shell output, never through read
    result = edit(ctx, "a", "c")
    assert not result.is_error
    assert path.read_text() == "c\nb\n"


def test_edit_unread_limits(ctx):
    path = ctx.workspace / "file"
    path.write_text("id = 1\nid = 2\n")
    blind = edit(ctx, "id", "k", replace_all=True)
    assert blind.is_error
    assert "2 places" in blind.content
    assert not edit(ctx, "id = 1", "id = 3").is_error  # exact and unique: fine
    # One exact edit is not a full picture: replacing the whole file still needs a read.
    assert "has not been read" in call(WriteTool(), ctx, file_path="file", content="x").content
    read(ctx)
    assert not call(WriteTool(), ctx, file_path="file", content="x").is_error


def test_edit_unread_needs_exact_match(ctx):
    path = ctx.workspace / "file"
    path.write_text("a  \nb  \n")
    result = edit(ctx, "a\nb", "c\nd")  # only a trailing-whitespace match
    assert result.is_error
    assert "has not been read" in result.content
    assert path.read_text() == "a  \nb  \n"


def test_edit_stale_after_read(ctx):
    path = ctx.workspace / "file"
    path.write_text("a")
    read(ctx)
    path.write_text("ab")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    result = edit(ctx, "a", "c")  # exact and unique: the stale read does not matter
    assert not result.is_error
    assert path.read_text() == "cb"


def test_edit_stale_needs_exact_match(ctx):
    path = ctx.workspace / "file"
    path.write_text("a\nb\n")
    read(ctx)
    path.write_text("a  \nb  \n")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    result = edit(ctx, "a\nb", "c\nd")  # only a trailing-whitespace match
    assert result.is_error
    assert "changed on disk" in result.content
    assert path.read_text() == "a  \nb  \n"


def test_edit_crlf_bom(ctx):
    path = ctx.workspace / "file"
    path.write_bytes(b"\xef\xbb\xbfa\r\nb\r\n")
    read(ctx)
    edit(ctx, "a", "c")
    assert path.read_bytes() == b"\xef\xbb\xbfc\r\nb\r\n"


@pytest.mark.parametrize(
    ("content", "old", "new", "expected", "match"),
    [
        ("a\nb\n", "1: a\n2: b", "1: c\n2: d", "c\nd\n", "line-number"),
        ("a  \nb  \n", "a\nb", "c\nd", "c\nd\n", "trailing whitespace"),
        ("    a\n        b\n", "a\n    b", "c\n    d", "    c\n        d\n", "indentation"),
        ("“hello”\n", '"hello"', "bye", "bye\n", "Unicode punctuation"),
        ("a–b\n", "a-b", "c", "c\n", "Unicode punctuation"),
    ],
)
def test_fallback(ctx, content, old, new, expected, match):  # noqa: PLR0917
    path = ctx.workspace / "file"
    path.write_text(content, encoding="utf-8", newline="")
    read(ctx)
    result = edit(ctx, old, new)
    assert not result.is_error
    assert match in result.content
    assert path.read_text(encoding="utf-8") == expected


def test_ambiguous_fallback(ctx):
    path = ctx.workspace / "file"
    path.write_text("a  \na   \n")
    read(ctx)
    assert edit(ctx, "a    ", "b").is_error
    assert path.read_text() == "a  \na   \n"


def test_edit_missing_file(ctx):
    assert edit(ctx, "x", "y").is_error


def test_edit_shows_the_changed_region_with_new_line_numbers(ctx):
    path = ctx.workspace / "file"
    path.write_text("".join(f"line{i}\n" for i in range(1, 31)))
    read(ctx)
    result = edit(ctx, "line10\n", "line10\nnew_a\nnew_b\nnew_c\n")
    assert not result.is_error
    snippet = result.content.split("The edited region now reads:\n")[1].splitlines()
    assert snippet[0] == "8: line8"
    assert "11: new_a" in snippet
    assert "13: new_c" in snippet
    assert snippet[-1] == "16: line13"


def test_edit_snippet_caps_long_regions(ctx):
    from karox6.tools.edit import SNIPPET_MAX_LINES, changed_snippet

    after = "\n".join(f"n{i}" for i in range(100)) + "\n"
    text = changed_snippet("x\n", after)
    assert len(text.splitlines()) == SNIPPET_MAX_LINES + 3  # blank, header, lines, ...
    assert text.endswith("...")


def test_edit_replace_all_has_no_snippet(ctx):
    (ctx.workspace / "file").write_text("x\ny\nx\n")
    read(ctx)
    result = call(
        EditTool(), ctx, file_path="file", old_string="x", new_string="z", replace_all=True
    )
    assert "edited region" not in result.content


def _edited(ctx, before, old, new):
    path = ctx.workspace / "f.py"
    path.write_text(before, encoding="utf-8", newline="")
    asyncio.run(ReadTool().run({"file_path": "f.py"}, ctx))
    args = {"file_path": "f.py", "old_string": old, "new_string": new}
    result = asyncio.run(EditTool().run(args, ctx))
    return result, path.read_bytes().decode()


@pytest.mark.parametrize(
    ("before", "old", "new"),
    [
        ("if a:\n\treturn a\n", "    return a", "    return b"),
        ("if a:\n    return a\n", "\treturn a", "\treturn b"),
    ],
)
def test_an_edit_never_mixes_tabs_and_spaces(ctx, before, old, new):
    result, after = _edited(ctx, before, old, new)
    assert result.is_error
    assert after == before


def test_a_shifted_edit_takes_the_indentation_of_the_file(ctx):
    before = "class A:\n\tdef f(self):\n\t\treturn 1\n"
    old, new = "def f(self):\n\treturn 1", "def f(self):\n\tx = 2\n\treturn x"
    assert _edited(ctx, before, old, new)[1] == (
        "class A:\n\tdef f(self):\n\t\tx = 2\n\t\treturn x\n"
    )
    back = "def f():\n    return 1\n"
    assert _edited(ctx, back, "    def f():\n        return 1", "    def f():\n        return 2")[
        1
    ] == ("def f():\n    return 2\n")


@pytest.mark.parametrize(
    ("old", "new", "after"),
    [
        ("\ndef b():\n    return 2\n", "\ndef b():\n    return 3\n", "\ndef b():\n    return 3\n"),
        ("def b():\n    return 2\n", "def b():\n    return 3\n\n", "\ndef b():\n    return 3\n\n"),
        ("\ndef b():\n    return 2\n", "def b():\n    return 3\n", "def b():\n    return 3\n"),
        (
            "\n\n\ndef b():\n    return 2",
            "\n\n\ndef b():\n    return 3",
            "\ndef b():\n    return 3\n",
        ),
    ],
)
def test_a_loose_edit_keeps_blank_lines_as_asked(ctx, old, new, after):
    head = "def a():\n    return 1\n"
    result, text = _edited(ctx, head + "\ndef b():  \n    return 2\n", old, new)
    assert not result.is_error
    assert text == head + after


def test_edit_refuses_a_huge_file_at_once(ctx, monkeypatch):
    monkeypatch.setattr("karox6.tools.edit.READ_MAX_FILE_BYTES", 10)
    (ctx.workspace / "file").write_text("x" * 20)
    assert "too large" in edit(ctx, "x", "y").content


def test_lines_of_many_matches_are_counted_in_one_pass():
    from karox6.tools.edit_match import _match_lines

    assert _match_lines("0\n00\n\n0", "0") == [1, 2, 2, 4]
    began = time.monotonic()
    assert len(_match_lines("0,1\n" * 200_000, "0")) == 200_000
    assert time.monotonic() - began < 5


def test_write_replaces_an_unread_stub_that_git_has_and_shows_a_longer_file(ctx):
    ws = ctx.workspace
    (ws / "stub.py").write_text("def to_rna(strand):\n    pass\n")
    (ws / "long.py").write_text("".join(f"line_{n} = {n}\n" for n in range(100)))
    (ws / "huge.py").write_text("x = 1\n" * 5000)
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "x")
    (ws / "own.txt").write_text("not in git\n")
    ctx.files = FileTracker(ws)

    def write(name):
        return call(WriteTool(), ctx, file_path=name, content="new\n")

    done = write("stub.py")
    assert not done.is_error
    assert done.content.endswith("had not read:\n- def to_rna(strand):\n-     pass")
    assert (ws / "stub.py").read_text() == "new\n"
    assert "def" not in write("stub.py").content  # its own text now
    refused = write("long.py")
    assert refused.is_error
    assert "100: line_99 = 99" in refused.content
    assert not write("long.py").is_error  # it has seen it
    for name in ("huge.py", "own.txt"):
        assert write(name).is_error
        assert write(name).content.endswith("Read it first, then retry.")
    git(ws, "checkout", "-q", "stub.py")
    (ws / "stub.py").write_text("changed by someone\n")  # git has another version
    assert "changed on disk" in write("stub.py").content


def test_write_loses_nothing_git_does_not_have(ctx, monkeypatch):
    ws = ctx.workspace
    for name in ("hidden.py", "skipped.py", "late.py", "read.py"):
        (ws / name).write_text("x = 1\n")
    (ws / "wide.py").write_text("x = '" + "a" * 5000 + "'\n")
    (ws / "tall.py").write_text("x\n" * 3000)
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "x")
    git(ws, "update-index", "--assume-unchanged", "hidden.py")
    git(ws, "update-index", "--skip-worktree", "skipped.py")
    ctx.files = FileTracker(ws)
    for name in ("hidden.py", "skipped.py"):
        (ws / name).write_text("mine = 1\n")
    call(ReadTool(), ctx, file_path="read.py")
    (ws / "read.py").write_text("x = 1  # and a newer version\n")
    git(ws, "commit", "-qam", "y")
    in_git = FileTracker.in_git

    def and_then_the_user_saves(files, path):
        known = in_git(files, path)
        if path.name == "late.py":
            path.write_text("mine = 2\n")
        return known

    monkeypatch.setattr(FileTracker, "in_git", and_then_the_user_saves)
    for name in ("hidden.py", "skipped.py", "late.py", "read.py", "wide.py", "tall.py"):
        before = (ws / name).read_text()
        for _ in range(2):
            assert call(WriteTool(), ctx, file_path=name, content="new\n").is_error, name
        assert name == "late.py" or (ws / name).read_text() == before
    assert (ws / "late.py").read_text() == "mine = 2\n"


def test_an_unread_link_is_not_written_through(ctx, tmp_path_factory):
    ws, outside = ctx.workspace, tmp_path_factory.mktemp("home") / "notes.txt"
    outside.write_text("mine\n")
    try:
        (ws / "notes.txt").symlink_to(outside)
    except OSError:
        pytest.skip("no right to make links here")
    git(ws, "init", "-q")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "x")
    ctx.files = FileTracker(ws)
    assert call(WriteTool(), ctx, file_path="notes.txt", content="new\n").is_error
    assert outside.read_text() == "mine\n"
    assert "mine" not in call(ReadTool(), ctx, file_path="docs/notes.txt").content
    (ws / "docs").mkdir()
    (ws / "docs" / "other.txt").write_text("ours\n")
    git(ws, "add", "-A")
    (ws / "docs" / "other.txt").unlink()
    (ws / "docs").rmdir()
    (outside.parent / "other.txt").write_text("mine\n")
    (ws / "docs").symlink_to(outside.parent, target_is_directory=True)
    assert "mine" not in call(ReadTool(), ctx, file_path="src/other.txt").content
