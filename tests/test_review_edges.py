"""fint: what goes to the second model at the edges, and repairs that never begin."""

from __future__ import annotations

import os
import threading

import pytest

from karox6.core.messages import Price, Usage
from karox6.core.reviewdiff import MAX_NOTED, SECRET, Change
from karox6.core.reviewpack import Pack
from karox6.mcp.redact import redact
from karox6.providers.base import ProviderError
from scripted import Turn
from session_kit import finish, run
from test_review import (
    FAULT,
    OLD,
    RIGHT,
    WRONG,
    asked,
    fint,
    project,  # noqa: F401 - a fixture
    says,
    told,
    write,
)
from test_reviewpack import (
    git,
    packed,  # noqa: F401 - a fixture
    put,
)

EMPTY = Turn(error=ProviderError("empty_response", "the model returned nothing"))
BIG = Usage(input_tokens=1_000_000, output_tokens=10)


def shell(command):
    return Turn(calls=[("bash", {"command": command})])


def sent(session):
    return asked(session)[0].messages[0].content


@pytest.mark.parametrize(
    ("repair", "limits"),
    [
        ([EMPTY] * 9, {}),
        ([Turn(text="", finish_reason="length")] * 9, {}),
        ([Turn(text="I can", finish_reason="content_filter")], {}),
        (
            [Turn(calls=[("read", {"file_path": "lib.py"})], usage=BIG), Turn(text="never")],
            {"price": Price(1, 1), "max_cost_usd": 0.5},
        ),
    ],
)
def test_a_repair_that_changed_nothing_leaves_the_work_finished(project, repair, limits):
    session = fint(project, [write(WRONG), Turn(text="done"), *repair], [says(FAULT)], **limits)
    events = run(session, "halve it")
    assert finish(events).status == "completed"
    assert finish(events).final_text == "done"
    assert told(events)[-1].startswith("nothing was repaired: ")


def test_a_repair_broken_off_after_a_change_is_not_finished(project):
    first = [write(WRONG), Turn(text="done"), write(RIGHT), *[EMPTY] * 9]
    assert finish(run(fint(project, first, [says(FAULT)]), "halve it")).status == "error"


def test_a_key_cut_by_what_is_shown_stays_here():
    body = [f"{n:5}+ MIIEpAIBAAKCAQEA{n}abc" for n in range(13, 30)]
    text = "\n".join(['   12+ KEY = """-----BEGIN RSA PRIVATE KEY-----', *body, "      ..."])
    assert "MIIE" not in redact(text)


@pytest.mark.skipif(os.name == "nt", reason="links need a right on Windows")
def test_a_link_is_not_followed(packed, tmp_path):
    (tmp_path / "hidden").write_text("password is swordfish\n")
    (tmp_path / "shown").symlink_to("hidden")
    text = packed({"lib.py": OLD}, {"lib.py": WRONG}, ["shown"])
    assert "swordfish" not in text
    assert "a link to hidden" in text


def test_a_file_of_the_user_committed_in_the_turn_stays_here(project):
    (project / "mine.py").write_text("from lib import half\nprint(half(8), 'private')\n")
    commit = "git add -A && git -c user.name=t -c user.email=t@t commit -qm y"
    session = fint(project, [write(WRONG), shell(commit), Turn(text="done")], [says()])
    run(session, "halve it")
    assert "half" in sent(session)
    assert "private" not in sent(session)


def test_the_conversations_in_the_project_stay_here(project):
    (project / ".gitignore").write_text("")
    session = fint(project, [write(WRONG), Turn(text="done")], [says()])
    run(session, "halve it")
    assert session.config.home.is_relative_to(project)
    assert "session.jsonl" not in sent(session)


@pytest.mark.parametrize("name", [".npmrc", "a/.netrc", "secrets.yaml", "x.tfvars", "k.ppk"])
def test_more_files_that_go_to_nobody(name):
    assert SECRET.search(name)
    assert not SECRET.search("secrets.py")


def test_a_deleted_test_is_told(packed, tmp_path):
    (tmp_path / "tests").mkdir()
    old = {"lib.py": OLD, "tests/test_lib.py": "def test_half():\n    assert False\n"}
    packed(old, {})
    (tmp_path / "tests/test_lib.py").unlink()
    assert "tests/test_lib.py: deleted" in Pack(tmp_path, "HEAD", ()).text()


def test_a_renamed_module_and_who_imports_it(packed, tmp_path):
    packed({"library.py": OLD, "app.py": "import library\n"}, {})
    git(tmp_path, "mv", "library.py", "core.py")
    text = Pack(tmp_path, "HEAD", ()).text()
    assert "library.py: now core.py" in text
    assert "app.py:1: import library" in text


def test_an_empty_file_that_is_gone(packed, tmp_path):
    packed({"a b/__init__.py": "", "x.py": OLD}, {})
    (tmp_path / "a b/__init__.py").unlink()
    assert "a b/__init__.py: deleted" in Pack(tmp_path, "HEAD", ()).text()


def test_the_outer_function_is_whole(packed):
    old = "def outer():\n    a = 1\n\n    def inner():\n        return 1\n\n    return 2\n"
    text = packed({"m.py": old}, {"m.py": old.replace("return", "return 5 +")})
    assert "--- m.py lines 1-7 (+: changed)" in text


def test_a_byte_order_mark(packed):
    old = "\ufeff" + "x = 1\n" * 30 + "def low():\n" + "    a = 1\n" * 30 + "    return 1\n"
    text = packed({"m.py": old}, {"m.py": old.replace("return 1", "return 2")})
    assert "--- m.py lines 31-62 (+: changed)" in text


def test_brackets_in_a_name_are_no_pattern(packed):
    old = {"[id].js": "one\n", "i.js": "one\n"}
    text = packed(old, {"[id].js": "two\n", "i.js": "three\n"})
    assert text.count("+three") == 1


def test_a_generated_file_is_not_counted_line_by_line(packed, tmp_path):
    packed({"lib.py": OLD}, {})
    put(tmp_path, {"data.csv": "1,2\n" * 100_000, "table.py": "1\n" * 100_000})
    change = Change.read(tmp_path, "HEAD", ["data.csv", "table.py"])
    assert len(change.near["data.csv"]) == 1
    assert len(change.near["table.py"]) == MAX_NOTED


def test_git_is_not_asked_for_what_nobody_will_see(packed, monkeypatch):
    asked_git = []
    diff = Pack._diff
    monkeypatch.setattr(Pack, "_diff", lambda *a: asked_git.append(a) or diff(*a))
    files = {f"f{n}.js": "x = 1;\n" * 900 for n in range(40)}
    packed(files, {name: "y = 22;\n" * 900 for name in files})
    assert len(asked_git) < 10


def test_git_status_runs_beside_the_interface(project, monkeypatch):
    session = fint(project, [write(WRONG), Turn(text="done")], [says()])
    where = []
    changed = type(session.files).changed_files

    def noted(files):
        where.append(threading.current_thread() is threading.main_thread())
        return changed(files)

    monkeypatch.setattr(type(session.files), "changed_files", noted)
    run(session, "halve it")
    assert where
    assert not any(where)


def test_a_changed_picture_is_named(packed):
    text = packed({"a.png": b"\0one", "b.js": "1\n"}, {"a.png": b"\0two", "b.js": "2\n"})
    assert "a.png" in text


def test_what_is_cut_says_so(packed):
    new = "".join(f"line({n});\n" for n in range(9_000))
    text = packed({"lib.py": OLD}, {"a.js": new, "test_b.py": new}, ["a.js", "test_b.py"])
    assert "line(1500);" in text  # one file has the room of the section
    assert text.count("\n(cut)") >= 2


def test_a_helper_written_before_is_shown_once_git_knows_it(project):
    helper = "def helper():\n    return 'the body'\n"
    now = [write("from helper import helper\n\n\ndef half(n):\n    return helper()\n")]
    first = [write(helper, "helper.py"), Turn(text="a"), *now, shell("git add helper.py")]
    session = fint(project, [*first, Turn(text="b")], [says(), says()])
    run(session, "a helper")
    run(session, "use it")
    assert "the body" in asked(session)[1].messages[0].content


def test_what_was_taken_out_of_a_renamed_test(packed, tmp_path):
    test = "def test_a():\n" + "    x = 1\n" * 20 + "    assert low() == 3\n"
    packed({"tests/test_a.py": test}, {})
    git(tmp_path, "mv", "tests/test_a.py", "tests/test_b.py")
    put(tmp_path, {"tests/test_b.py": test.replace("    assert low() == 3\n", "")})
    text = Pack(tmp_path, "HEAD", ()).text()
    assert "-    assert low() == 3" in text


def test_what_is_not_shown_is_named(packed):
    files = {f"f{n}.js": "x = 1;\n" * 900 for n in range(10)}
    text = packed(files, {name: "y = 22;\n" * 900 for name in files})
    assert "changed, too, but not shown here: " in text
    assert all(name in text for name in files)


def test_a_repair_that_only_looked_changed_nothing(project):
    first = [write(WRONG), Turn(text="done"), shell("cat lib.py"), *[EMPTY] * 9]
    end = finish(run(fint(project, first, [says(FAULT)]), "halve it"))
    assert (end.status, end.final_text) == ("completed", "done")


def test_committed_conversations_stay_here(project):
    (project / ".gitignore").write_text("")
    commit = "git add -A && git -c user.name=t -c user.email=t@t commit -qm y"
    session = fint(project, [write(WRONG), shell(commit), Turn(text="done")], [says()])
    run(session, "halve it")
    assert "half" in sent(session)
    assert "session.jsonl" not in sent(session)


@pytest.mark.skipif(os.name == "nt", reason="no such names on Windows")
def test_a_quote_in_a_name(packed):
    text = packed({'we"ird.js': "1\n"}, {'we"ird.js': "22\n"})
    assert "+22" in text
