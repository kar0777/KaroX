"""The text a reviewer gets: a change and the code around it."""

from __future__ import annotations

import subprocess
import time

import pytest

from karox6.core.reviewpack import Pack


def git(root, *args):
    who = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "core.autocrlf=false"]
    subprocess.run(["git", *who, *args], cwd=root, check=True, capture_output=True)


def put(root, files):
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(text if isinstance(text, bytes) else text.encode())


@pytest.fixture
def packed(tmp_path):
    def make(old, now, new=(), settings=(), **kwargs):
        git(tmp_path, "init", "-q")
        put(tmp_path, old)
        git(tmp_path, "add", ".")
        git(tmp_path, "commit", "-qm", "x")
        for key, value in settings:
            git(tmp_path, "config", key, value)
        put(tmp_path, now)
        return Pack(tmp_path, "HEAD", new, **kwargs).text()

    return make


LIB = "import os\n\n\ndef rare_name(a):\n    return a\n\n\ndef low(x):\n    return rare_name(x)\n"
USE = "from lib import low\n\n\ndef top():\n    return low(1)\n"


def test_the_code_around_a_change(packed):
    now = LIB.replace("rare_name(x)", "rare_name(x) + 1")
    test = "def test_low():\n    assert True\n"
    text = packed({"lib.py": LIB, "use.py": USE}, {"lib.py": now, "test_lib.py": test})
    assert "    9+     return rare_name(x) + 1" in text
    assert "--- lib.py lines 4-5: rare_name\n" in text
    assert "use.py lines 4-5: top uses low" in text
    assert "--- lines the change removed\n    return rare_name(x)" in text


@pytest.mark.parametrize(
    "settings",
    [
        [("diff.noprefix", "true")],
        [("diff.mnemonicPrefix", "true")],
        [("color.ui", "always"), ("color.diff", "always")],
        [("diff.external", "false"), ("diff.interHunkContext", "50")],
    ],
)
def test_whatever_git_is_told(packed, settings):
    now = {"lib.py": LIB.replace("(x)\n", "(x) + 1\n"), "a.txt": "two\n"}
    text = packed({"lib.py": LIB, "a.txt": "one\n"}, now, settings=settings)
    assert "    9+     return rare_name(x) + 1" in text
    assert "    1+ " not in text
    assert "\n+two\n" in text
    assert "\x1b" not in text


@pytest.mark.parametrize("name", ["имя.py", "with space.py", "sub/é b.py"])
def test_odd_file_names(packed, name):
    text = packed({name: LIB}, {name: LIB.replace("(x)\n", "(x) + 1\n")})
    assert f"--- {name} lines 8-9 (+: changed)" in text


def test_lines_that_look_like_headers(packed):
    old = {"lib.py": LIB, "q.sql": "a\n-- b\n"}
    now = {"lib.py": LIB.replace("import os", "++ b/zzz.py"), "q.sql": "a\n"}
    text = packed(old, now)
    assert "    1+ ++ b/zzz.py" in text
    assert "-- b" in text


def test_a_form_feed_ends_no_line(packed):
    old = "A = 1\n\f\n" + LIB
    text = packed({"lib.py": old}, {"lib.py": old.replace("(x)\n", "(x) + 1\n")})
    assert "lib.py lines 10-11 (+: changed)" in text
    assert "   11+     return rare_name(x) + 1" in text


def test_pictures_do_not_push_the_code_out(packed):
    pictures = {f"assets/{n}.png": b"\x89PNG\0" + b"\xff" * 20_000 for n in range(8)}
    now = {**pictures, "lib.py": LIB.replace("(x)\n", "(x) + 1\n")}
    text = packed({"lib.py": LIB}, now, new=list(pictures))
    assert "rare_name(x) + 1" in text
    assert "new file assets/0.png\n(binary)" in text
    assert len(text) < 4000


def test_a_deleted_file(packed, tmp_path):
    packed({"lib.py": LIB, "gone.py": "GONE = 1\n"}, {})
    (tmp_path / "gone.py").unlink()
    assert "GONE = 1" in Pack(tmp_path, "HEAD", []).text()


def test_nothing_changed_is_nothing_to_read(packed):
    assert packed({"lib.py": LIB}, {}) == ""


def test_it_gives_up_in_time(packed):
    with pytest.raises(TimeoutError):
        packed({"lib.py": LIB}, {"lib.py": LIB + "A = 1\n"}, until=time.monotonic() - 1)


def test_no_git_is_an_error(tmp_path):
    with pytest.raises(OSError, match="git diff failed"):
        Pack(tmp_path, "HEAD", []).text()


def test_a_large_change_is_quick(packed):
    many = "".join(f"def function_{n}(a):\n    return a + {n}\n\n\n" for n in range(1500))
    started = time.monotonic()
    text = packed({"lib.py": many}, {"lib.py": many.replace("a +", "a -")})
    assert len(text) <= 64_000
    assert time.monotonic() - started < 20
