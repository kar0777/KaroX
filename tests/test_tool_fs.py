import asyncio
import os
import sys
import time
from pathlib import Path

import pytest

from karox6.tools.edit import EditTool
from karox6.tools.fs import ReadTool, WriteTool


def call(tool, ctx, **args):
    return asyncio.run(tool.run(args, ctx))


def read(ctx, **args):
    return call(ReadTool(), ctx, file_path="file", **args)


def edit(ctx, old, new, **args):
    return call(EditTool(), ctx, file_path="file", old_string=old, new_string=new, **args)


def test_numbering_and_footer(ctx):
    (ctx.workspace / "file").write_text("one\ntwo\nthree\n")
    result = read(ctx, offset=2, limit=1)
    assert "2: two" in result.content
    assert "Use offset=3" in result.content
    assert "End of file - 3 lines" in read(ctx, offset=3).content


def test_long_line(ctx):
    (ctx.workspace / "file").write_text("x" * 3000)
    assert "line truncated to 2000 chars" in read(ctx).content


def test_size_cap(ctx):
    (ctx.workspace / "file").write_text(("x" * 1000 + "\n") * 100)
    result = read(ctx)
    assert result.meta["lines"][1] < 100
    assert "Use offset=" in result.content
    assert len(result.content.encode()) < 52 * 1024


def test_bom_crlf(ctx):
    (ctx.workspace / "file").write_bytes(b"\xef\xbb\xbfhello\r\nworld\r\n")
    result = read(ctx)
    assert "1: hello\n2: world" in result.content


def test_empty(ctx):
    (ctx.workspace / "file").touch()
    assert "Empty file" in read(ctx).content


def test_missing(ctx):
    assert read(ctx).is_error


def test_binary(ctx):
    (ctx.workspace / "file").write_bytes(b"x\0y")
    assert "binary" in read(ctx).content


def test_directory(ctx):
    (ctx.workspace / "dir").mkdir()
    (ctx.workspace / "dir" / "a").touch()
    result = call(ReadTool(), ctx, file_path="dir")
    assert "directory" in result.content
    assert "a" in result.content


def test_offset_past_end(ctx):
    (ctx.workspace / "file").write_text("one")
    assert read(ctx, offset=2).is_error


def test_read_observes(ctx):
    path = ctx.workspace / "file"
    path.write_text("one")
    read(ctx)
    assert ctx.files.check_fresh(path) is None


def test_create_parents(ctx):
    result = call(WriteTool(), ctx, file_path="nested/file", content="hello")
    assert "Created" in result.content
    assert (ctx.workspace / "nested/file").read_text() == "hello"


def test_write_requires_read(ctx):
    (ctx.workspace / "file").write_text("old")
    assert call(WriteTool(), ctx, file_path="file", content="new").is_error


def test_write_after_read(ctx):
    path = ctx.workspace / "file"
    path.write_text("old")
    read(ctx)
    result = call(WriteTool(), ctx, file_path="file", content="new")
    assert "Updated" in result.content
    assert path.read_text() == "new"


def test_write_stale(ctx):
    path = ctx.workspace / "file"
    path.write_text("old")
    read(ctx)
    path.write_text("newer")
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    assert "changed on disk" in call(WriteTool(), ctx, file_path="file", content="x").content


def test_write_crlf(ctx):
    path = ctx.workspace / "file"
    path.write_bytes(b"a\r\nb\r\n")
    read(ctx)
    call(WriteTool(), ctx, file_path="file", content="c\nd\n")
    assert path.read_bytes() == b"c\r\nd\r\n"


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


def test_read_default_first_line(ctx):
    (ctx.workspace / "file").write_text("first\nsecond\n")
    assert "1: first" in read(ctx).content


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


def test_read_several_files_in_one_call(ctx):
    (ctx.workspace / "a.txt").write_text("alpha\n")
    (ctx.workspace / "b.txt").write_text("beta\n")
    result = call(ReadTool(), ctx, file_paths=["a.txt", "missing.txt", "b.txt"])
    assert not result.is_error
    text = result.content
    assert text.index("<path>a.txt</path>") < text.index("missing.txt") < text.index("b.txt")
    assert "1: alpha" in text
    assert "1: beta" in text
    assert "missing.txt does not exist" in text
    assert ctx.files.seen(ctx.workspace / "a.txt")
    assert ctx.files.seen(ctx.workspace / "b.txt")


def test_read_several_files_share_one_byte_budget(ctx):
    from karox6.tools.fs import READ_MAX_BYTES

    line = "x" * 99 + "\n"
    (ctx.workspace / "big.txt").write_text(line * (READ_MAX_BYTES // 100 + 50))
    (ctx.workspace / "big2.txt").write_text(line * 100)
    result = call(ReadTool(), ctx, file_paths=["big.txt", "big2.txt"])
    first, second = result.content.split("<path>big2.txt</path>")
    assert "Use offset=" in first
    assert "Use offset=" in second or "(Not read" in second
    assert len(result.content.encode()) < READ_MAX_BYTES + 2_000


def test_read_needs_a_path(ctx):
    assert call(ReadTool(), ctx).is_error
    assert call(ReadTool(), ctx, file_paths=["nope"]).is_error


def test_read_many_caps_files_and_counts_errors(ctx):
    from karox6.tools.fs import READ_MAX_FILES

    paths = [f"missing{i}.txt" for i in range(READ_MAX_FILES + 30)]
    result = call(ReadTool(), ctx, file_paths=paths)
    assert result.content.count("does not exist") == READ_MAX_FILES
    assert "(+10 more)" in result.content
    assert len(result.content) < 5_000


def test_read_many_rejects_offset_and_limit(ctx):
    (ctx.workspace / "a.txt").write_text("a\n")
    assert call(ReadTool(), ctx, file_paths=["a.txt"], limit=5).is_error


def test_huge_file_is_refused_with_a_hint(ctx, monkeypatch):

    monkeypatch.setattr("karox6.tools.fs.READ_MAX_FILE_BYTES", 10)
    (ctx.workspace / "file").write_text("x" * 100)
    result = read(ctx, limit=1)
    assert result.is_error
    assert "grep" in result.content


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no FIFOs here")
def test_fifo_is_not_read(ctx):
    os.mkfifo(ctx.workspace / "file")
    result = read(ctx)
    assert result.is_error
    assert "not a regular file" in result.content


def test_edit_keeps_bytes_that_are_not_utf8(ctx):
    (ctx.workspace / "file").write_bytes(b"name = 'caf\xe9'\nvalue = 1\n")
    read(ctx)
    result = edit(ctx, "value = 1", "value = 2")
    assert not result.is_error
    assert (ctx.workspace / "file").read_bytes() == b"name = 'caf\xe9'\nvalue = 2\n"


def test_edit_keeps_mixed_line_endings(ctx):
    (ctx.workspace / "file").write_bytes(b"a = 1\r\nb = 2\nc = 3\n")
    read(ctx)
    assert not edit(ctx, "b = 2", "b = 20").is_error
    assert (ctx.workspace / "file").read_bytes() == b"a = 1\r\nb = 20\nc = 3\n"


def test_failed_write_leaves_the_old_file(ctx, monkeypatch):
    from karox6.tools import atomic

    (ctx.workspace / "file").write_text("keep me\n")
    read(ctx)

    def boom(src, dst):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(atomic.os, "replace", boom)
    result = edit(ctx, "keep me", "changed")
    assert result.is_error
    assert (ctx.workspace / "file").read_text() == "keep me\n"
    assert [p.name for p in ctx.workspace.iterdir()] == ["file"]  # no temp file left


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_write_keeps_the_file_mode(ctx):
    path = ctx.workspace / "file"
    path.write_text("#!/bin/sh\necho hi\n")
    path.chmod(0o755)
    read(ctx)
    assert not edit(ctx, "echo hi", "echo bye").is_error
    assert path.stat().st_mode & 0o777 == 0o755


def test_edit_next_to_latin1_bytes_shows_and_logs_clean_text(ctx):
    import json

    (ctx.workspace / "file").write_bytes(b"x = 'caf\xe9'\ny = 1\n")
    read(ctx)
    result = edit(ctx, "y = 1", "y = 2")
    assert not result.is_error
    json.dumps(result.content, ensure_ascii=False).encode("utf-8")  # no lone surrogate


def test_msys_drive_paths_map_to_windows_drives():
    from karox6.tools.base import msys_to_windows

    assert msys_to_windows("/d/work/a.py") == "D:/work/a.py"
    assert msys_to_windows("/c") == "C:/"
    assert msys_to_windows("/c/") == "C:/"
    for unchanged in ("/tmp/x", "/usr/bin", "a/b", "/dd/x", "C:/x", ""):
        assert msys_to_windows(unchanged) == unchanged


@pytest.mark.skipif(sys.platform != "win32", reason="Windows path semantics")
def test_resolve_maps_msys_paths_on_windows(ctx):
    from pathlib import Path

    from karox6.tools.shell import ShellInfo

    ctx.shell = ShellInfo("bash", "bash", "git-bash")
    assert ctx.resolve("/d/work/a.py") == Path("D:/work/a.py")
    ctx.shell = ShellInfo("pwsh", "pwsh", "pwsh")  # PowerShell keeps its own meaning
    assert ctx.resolve("/d/work/a.py") != Path("D:/work/a.py")
    ctx.shell = ShellInfo("bash", "wsl-bash", "bash")  # a non-MSYS bash too
    assert ctx.resolve("/d/work/a.py") != Path("D:/work/a.py")


def test_a_file_outside_the_workspace_is_said_to_be(ctx, tmp_path):
    inside = call(WriteTool(), ctx, file_path="new.txt", content="a\n")
    assert "outside the workspace" not in inside.content
    scratch = tmp_path / "scratch" / "copy.txt"
    written = call(WriteTool(), ctx, file_path=str(scratch), content="a\n")
    assert written.content.endswith("(outside the workspace)")
    edited = call(EditTool(), ctx, file_path=str(scratch), old_string="a", new_string="b")
    assert "(outside the workspace)" in edited.content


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


def test_reading_several_files_shows_their_pictures(ctx):
    (ctx.workspace / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    (ctx.workspace / "notes.md").write_text("hello\n", encoding="utf-8")
    result = asyncio.run(ReadTool().run({"file_paths": ["shot.png", "notes.md"]}, ctx))
    assert result.images == [ctx.workspace / "shot.png"]


@pytest.mark.parametrize("codec", ["utf-16-le", "utf-16-be"])
def test_utf16_with_a_mark_is_read_and_edited_as_text(ctx, codec):
    path = ctx.workspace / "file"
    mark = "\ufeff".encode(codec)
    path.write_bytes(mark + "строка один\r\nстрока два\r\n".encode(codec))
    assert "1: строка один\n2: строка два\n" in read(ctx).content
    assert not edit(ctx, "два", "три").is_error
    assert path.read_bytes() == mark + "строка один\r\nстрока три\r\n".encode(codec)


def test_other_binary_files_with_that_mark_and_pdfs_stay_binary(ctx):
    for data in (b"\xff\xfe\0\0a\0\0\0", b"%PDF-1.4\n%x"):
        (ctx.workspace / "file").write_bytes(data)
        assert "binary" in read(ctx).content


def test_edit_refuses_a_huge_file_at_once(ctx, monkeypatch):
    monkeypatch.setattr("karox6.tools.edit.READ_MAX_FILE_BYTES", 10)
    (ctx.workspace / "file").write_text("x" * 20)
    assert "too large" in edit(ctx, "x", "y").content


@pytest.fixture
def russian(monkeypatch):
    monkeypatch.setattr("karox6.tools.proc._code_pages", lambda: ("cp866", "cp1251"))


def test_an_old_file_in_a_code_page_is_read_and_edited(ctx, russian):
    path = ctx.workspace / "file"
    path.write_bytes("Имя;Сумма\r\nИванов;10\r\n".encode("cp1251"))
    shown = read(ctx).content
    assert "1: Имя;Сумма\n2: Иванов;10" in shown
    assert "cp1251" in shown
    assert not edit(ctx, "Иванов", "Петров").is_error
    assert path.read_bytes() == "Имя;Сумма\r\nПетров;10\r\n".encode("cp1251")
    refused = edit(ctx, "Петров", "→")
    assert refused.is_error
    assert "cp1251" in refused.content
    assert path.read_bytes() == "Имя;Сумма\r\nПетров;10\r\n".encode("cp1251")


@pytest.mark.parametrize(
    "data", [b"x = 'caf\xe9'\n", "привет\n".encode() + "мир\n".encode("cp1251"), b"\xd0\x98\xd0"]
)
def test_a_page_that_does_not_fit_is_not_guessed(ctx, russian, data):
    path = ctx.workspace / "file"
    path.write_bytes(data + b"\ny = 1\n")
    assert "\ufffd" in read(ctx).content
    assert not edit(ctx, "y = 1", "y = 2").is_error
    assert path.read_bytes() == data + b"\ny = 2\n"


def test_a_file_named_in_other_letters_keeps_its_name(ctx):
    (ctx.workspace / "Readme.md").write_text("one\n")
    if not (ctx.workspace / "README.md").exists():
        pytest.skip("this file system tells the two names apart")
    assert not call(
        EditTool(), ctx, file_path="README.md", old_string="one", new_string="two"
    ).is_error
    assert [p.name for p in ctx.workspace.iterdir()] == ["Readme.md"]
    assert (ctx.workspace / "Readme.md").read_text() == "two\n"


MIXED = b"a = 1\r\nb = 2\nc = 3\r\nd = 4\ne = 5\r\n"


@pytest.mark.parametrize(
    ("old", "new", "after"),
    [
        # a block over both kinds of endings
        ("b = 2\nc = 3\n", "b = 20\nc = 3\n", b"a = 1\r\nb = 20\nc = 3\r\nd = 4\ne = 5\r\n"),
        (
            "a = 1\nb = 2",
            "a = 1\nx = 0\nb = 2",
            b"a = 1\r\nx = 0\nb = 2\nc = 3\r\nd = 4\ne = 5\r\n",
        ),
        ("b = 2\nc = 3\nd = 4\n", "", b"a = 1\r\ne = 5\r\n"),
        # found by looser matching
        ("  c = 3\n  d = 4", "  c = 30\n  d = 4", b"a = 1\r\nb = 2\nc = 30\r\nd = 4\ne = 5\r\n"),
        # the \r of the line before is not cut off
        ("\nb = 2\nc = 3", "\nb = 9", b"a = 1\r\nb = 9\r\nd = 4\ne = 5\r\n"),
    ],
)
def test_an_edit_of_several_lines_leaves_other_line_endings(ctx, old, new, after):
    (ctx.workspace / "file").write_bytes(MIXED)
    read(ctx)
    assert not edit(ctx, old, new).is_error
    assert (ctx.workspace / "file").read_bytes() == after


def test_replace_all_over_both_kinds_of_line_endings(ctx):
    (ctx.workspace / "file").write_bytes(b"x\r\ny\nz\nx\ny\r\nz\r\n")
    read(ctx)
    assert not edit(ctx, "x\ny", "x\nq", replace_all=True).is_error
    assert (ctx.workspace / "file").read_bytes() == b"x\r\nq\nz\nx\nq\r\nz\r\n"


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (b"\xef\xbb\xbf$a = 1\r\n", "\ufeff$б = 2\r\n$c = 3\r\n".encode()),
        ("\ufeff$a = 1\n".encode("utf-16-le"), "\ufeff$б = 2\n$c = 3\n".encode("utf-16-le")),
        (b"a\nb\nc\r\nd\n", "$б = 2\n$c = 3\n".encode()),  # one CRLF is no CRLF file
    ],
)
def test_write_keeps_the_mark_and_the_endings_of_the_old_file(ctx, before, after):
    (ctx.workspace / "file").write_bytes(before)
    read(ctx)
    args = {"file_path": "file", "content": "$б = 2\n$c = 3\n"}
    assert not asyncio.run(WriteTool().run(args, ctx)).is_error
    assert (ctx.workspace / "file").read_bytes() == after


def test_half_an_emoji_keeps_the_encoding_of_the_file(ctx):
    path = ctx.workspace / "file"
    path.write_bytes("\ufeffold\n".encode("utf-16-le"))
    read(ctx)
    call(WriteTool(), ctx, file_path="file", content="new \ud83d\n")
    assert path.read_bytes().decode("utf-16") == "new ?\n"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="no named pipes here")
def test_a_named_pipe_is_not_waited_for(ctx):
    from karox6.tools.apply_patch import ApplyPatchTool

    os.mkfifo(ctx.workspace / "file")
    patch = "*** Begin Patch\n*** Update File: file\n@@\n-a\n+b\n*** End Patch"
    results = [
        edit(ctx, "a", "b"),
        call(WriteTool(), ctx, file_path="file", content="x"),
        call(ApplyPatchTool(), ctx, input=patch),
    ]
    assert all(r.is_error and "regular file" in r.content for r in results)


def test_a_read_past_the_end_is_no_read(ctx):
    path = ctx.workspace / "file"
    path.write_text("one\n")
    read(ctx)
    path.write_text("one\nmine\n")
    assert read(ctx, offset=50).is_error
    result = call(WriteTool(), ctx, file_path="file", content="stale\n")
    assert "changed on disk" in result.content
    assert path.read_text() == "one\nmine\n"


def test_a_change_during_a_read_is_noticed(ctx, monkeypatch):
    path = ctx.workspace / "file"
    path.write_text("one\n")
    real = Path.read_bytes

    def slow(self):
        data = real(self)
        if self == path:
            path.write_text("one\nmine\n")
        return data

    monkeypatch.setattr(Path, "read_bytes", slow)
    read(ctx)
    monkeypatch.undo()
    result = call(WriteTool(), ctx, file_path="file", content="stale\n")
    assert "changed on disk" in result.content


def test_a_full_disk_does_not_empty_the_file(tmp_path, monkeypatch):
    import errno

    from karox6.tools import atomic

    def full(*_args, **_kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    path = tmp_path / "a.txt"
    path.write_text("old")
    monkeypatch.setattr(atomic.tempfile, "mkstemp", full)
    with pytest.raises(OSError, match="No space"):
        atomic.write_atomic(path, b"new")
    assert path.read_text() == "old"


def test_lines_of_many_matches_are_counted_in_one_pass():
    from karox6.tools.edit_match import _match_lines

    assert _match_lines("0\n00\n\n0", "0") == [1, 2, 2, 4]
    began = time.monotonic()
    assert len(_match_lines("0,1\n" * 200_000, "0")) == 200_000
    assert time.monotonic() - began < 5
