"""Files in other encodings and line endings."""

from __future__ import annotations

import pytest
from tests.tool_fs_kit import call, edit, read

from karox6.tools.fs import WriteTool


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


def test_edit_next_to_latin1_bytes_shows_and_logs_clean_text(ctx):
    import json

    (ctx.workspace / "file").write_bytes(b"x = 'caf\xe9'\ny = 1\n")
    read(ctx)
    result = edit(ctx, "y = 1", "y = 2")
    assert not result.is_error
    json.dumps(result.content, ensure_ascii=False).encode("utf-8")  # no lone surrogate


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


def test_half_an_emoji_keeps_the_encoding_of_the_file(ctx):
    path = ctx.workspace / "file"
    path.write_bytes("\ufeffold\n".encode("utf-16-le"))
    read(ctx)
    call(WriteTool(), ctx, file_path="file", content="new \ud83d\n")
    assert path.read_bytes().decode("utf-16") == "new ?\n"
