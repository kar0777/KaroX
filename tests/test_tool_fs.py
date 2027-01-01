"""Reading and writing files."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest
from tests.tool_fs_kit import call, edit, read

from karox6.tools.edit import EditTool
from karox6.tools.fs import ReadTool, WriteTool


def test_numbering_and_footer(ctx):
    (ctx.workspace / "file").write_text("one\ntwo\nthree\n")
    result = read(ctx, offset=2, limit=1)
    assert "2: two" in result.content
    assert "Use offset=3" in result.content
    assert "End of file - 3 lines" in read(ctx, offset=3).content


def test_a_long_folder_listing_says_what_is_left_out(ctx):
    for i in range(500):
        (ctx.workspace / f"f{i:03}").touch()
    assert "more entries" not in call(ReadTool(), ctx, file_path=".").content
    (ctx.workspace / "f500").touch()
    listed = call(ReadTool(), ctx, file_path=".").content
    assert "f499\n(1 more entries)" in listed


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


def test_read_default_first_line(ctx):
    (ctx.workspace / "file").write_text("first\nsecond\n")
    assert "1: first" in read(ctx).content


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


def test_reading_several_files_shows_their_pictures(ctx):
    (ctx.workspace / "shot.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00")
    (ctx.workspace / "notes.md").write_text("hello\n", encoding="utf-8")
    result = asyncio.run(ReadTool().run({"file_paths": ["shot.png", "notes.md"]}, ctx))
    assert result.images == [ctx.workspace / "shot.png"]


def test_a_file_named_in_other_letters_keeps_its_name(ctx):
    (ctx.workspace / "Readme.md").write_text("one\n")
    if not (ctx.workspace / "README.md").exists():
        pytest.skip("this file system tells the two names apart")
    assert not call(
        EditTool(), ctx, file_path="README.md", old_string="one", new_string="two"
    ).is_error
    assert [p.name for p in ctx.workspace.iterdir()] == ["Readme.md"]
    assert (ctx.workspace / "Readme.md").read_text() == "two\n"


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


def test_a_mistyped_path_leads_to_the_only_file_of_that_name(ctx):
    ws = ctx.workspace
    for folder, text in (("a", "one"), ("b", "two")):
        (ws / folder).mkdir()
        (ws / folder / "same.py").write_text(text)
    (ws / "a" / "only.py").write_text("x = 1\n")
    (ws / "b" / "long.py").write_text("x = 1\n" * 5000)
    found = call(ReadTool(), ctx, file_path="/work/b/only.py")
    assert not found.is_error
    assert "only.py does not exist. The only file of that name:\n<path>a/only.py" in found.content
    assert not call(WriteTool(), ctx, file_path="a/only.py", content="x = 2\n").is_error
    for name, there in (("same.py", "a/same.py, b/same.py"), ("x/long.py", "b/long.py")):
        missed = call(ReadTool(), ctx, file_path=name)
        assert missed.is_error
        assert missed.content.endswith(f"Of that name there is: {there}")
    assert call(ReadTool(), ctx, file_path="none.py").content == "Error: none.py does not exist."
