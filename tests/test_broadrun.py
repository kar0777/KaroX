"""KaroX's answer to a broad test run when final_check is offered."""

import asyncio
import json
import re
from pathlib import Path

import pytest
from tests.test_finalcheck import FIXED, LIB, NEW, PY, TESTS, fix, git, repo  # noqa: F401

from karox6.tools.broadrun import BroadRuns, cut, parse
from karox6.tools.finalcheck import FinalCheckTool
from karox6.tools.shell import ShellTool

T = ["tests"]


@pytest.mark.parametrize(
    ("command", "targets", "more"),
    [
        ("pytest", [], {}),
        ("python -m pytest tests -q 2>&1 | tail -8", T, {}),
        ('pytest tests/ -q &> /tmp/out.txt; echo "exit: $?"', T, {}),
        (
            "timeout 900 pytest pkg/tests other -q | grep -E 'FAILED|passed' | head",
            ["pkg/tests", "other"],
            {},
        ),
        (
            "pytest a/test_a.py b/test_b.py c/test_c.py",
            ["a/test_a.py", "b/test_b.py", "c/test_c.py"],
            {},
        ),
        (
            'python3 -m pytest -m "not slow" tests',
            T,
            {"options": ["-m", "not slow"], "python": "python3"},
        ),
        ("pytest -munit tests", T, {"options": ["-munit"]}),
        ("uv run pytest tests", T, {"python": "uv run python"}),
        ("uv run --extra=dev pytest tests", T, {"python": "uv run --extra=dev python"}),
        (".venv/bin/pytest tests", T, {"python": ".venv/bin/python"}),
        ("source .venv/bin/activate && pytest tests", T, {"python": ".venv/bin/python"}),
        (
            ".venv/bin/python -m pytest -n 4 --tb short -x -p no:cacheprovider tests",
            T,
            {"options": ["-n", "4"], "python": ".venv/bin/python"},
        ),
        (
            "pytest tests --ignore=tests/slow --deselect tests/test_a.py::test_x -rf",
            T,
            {"options": ["--ignore=tests/slow", "--deselect", "tests/test_a.py::test_x"]},
        ),
        ("pytest tests -q 2>&1 | tail -4; git diff --stat; ruff check src", T, {}),
        ("(timeout 900 python -m pytest tests -q | tail -8); mypy src", T, {}),
        (
            "pytest tests | grep '^FAILED' | sed 's/ - .*//' | sort > /tmp/a.txt; wc -l /tmp/a.txt",
            T,
            {},
        ),
        ('T="a.py b.py"; pytest $T other', ["other"], {"listed": True}),
        ("pytest $(grep -l 'x|y' tests/*.py | tr '\\n' ' ') -q", [], {"listed": True}),
        ("pytest tests; pytest other", ["tests", "other"], {}),
        ("pytest tests | tail -1; rm -f /tmp/a.txt", T, {}),
        ("cd pkg && pytest", [], {"moved": ["pkg"]}),
        ("cd pkg && (pytest tests | tail -1; date +%s)", T, {"moved": ["pkg"]}),
        ("pytest tests --junitxml=/tmp/r.xml | sed 's/ - .*//' | sort | uniq -c", T, {}),
        # the comparison final_check makes, whatever its size
        (
            "pytest tests/test_a.py -q | tail -2; git stash -q; pytest tests/test_a.py -q; "
            "git stash pop -q && git status --short",
            ["tests/test_a.py"],
            {},
        ),
        (
            "git stash push -q -- lib.py && pytest tests/test_a.py::test_x; git stash pop",
            ["tests/test_a.py::test_x"],
            {},
        ),
    ],
)
def test_broad_runs_are_recognised(command, targets, more):
    found = parse(command)
    assert found is not None
    assert found.targets == targets
    want = {"options": [], "python": "python", "listed": False, "moved": [], **more}
    assert {k: getattr(found, k) for k in want} == want


@pytest.mark.parametrize(
    "command",
    [
        # narrow, or no run at all
        "pytest tests/test_a.py",
        "pytest tests/test_a.py tests/test_b.py -q",
        "pytest tests/test_a.py::test_x",
        "pytest tests -k name",
        "pytest --lf",
        "pytest --version",
        "pytest tests --collect-only -q",
        "ls tests | head",
        "grep -rn pytest pyproject.toml",
        "python -m unittest discover tests",
        "tox -e py312",
        "",
        # it changes something
        "echo 'FIX = True' > src/config.py && pytest tests",
        "echo x>src/config.py; pytest tests",
        "> src/lib.py && pytest tests",
        "cat a.py b.py >> src/out.py; pytest tests",
        "pytest tests > report.txt",
        "pytest tests > /tmp/../testbed/report.txt",
        "echo x | tee src/lib.py && pytest tests",
        "ls *.bak | xargs rm -f && pytest tests",
        "echo | awk '{print 1 > \"src/lib.py\"}' && pytest tests",
        "source scripts/setup.sh && pytest tests",
        "sed -i s/a/b/ lib.py && pytest tests",
        "sed -Ei s/a/b/ lib.py && pytest tests",
        "sed -n 'w src/lib.py' a.py && pytest tests",
        "sed 's/a/b/w lib.py' a.py && pytest tests",
        "sort -o lib.py a.txt; pytest tests",
        "git diff --output=x.patch; pytest tests",
        "ruff check --fix src; pytest tests",
        "ruff format src; pytest tests",
        "git checkout lib.py; pytest tests",
        "pytest tests && git commit -am x",
        "rm -rf build && pytest tests",
        "rm -rf /tmp/../testbed; pytest tests",
        "python setup.py build && pytest tests",
        "echo () { rm -rf build; }; echo hi; pytest tests",
        "cat <<'EOF' > x.py\npytest tests\nEOF",
        "cat <<< x; pytest tests",
        "diff <(python generate.py) a.txt && pytest tests",
        "pytest $(touch x; ls tests) tests",
        "pytest `ls tests`",
        "echo \"$(echo ')'; rm -rf build)\" && pytest tests",
        'pytest $(grep ")" a.txt; pip install -e .) tests',
        # stash work that is no comparison
        "git stash; git stash pop",
        "git stash; pytest tests",
        "git stash pop && pytest tests/test_a.py",
        "git stash pop && pytest tests",
        "git stash drop && pytest tests",
        "git stash apply; pytest tests",
        # final_check would test something else
        "PYTHONPATH=src pytest tests",
        "export PYTHONPATH=src; pytest tests",
        "PYTHONPATH=src; pytest tests",
        "pytest --cov mypkg tests/test_a.py",
        "pytest tests --cov=mypkg --cov-report=term-missing",
        "pytest --ds proj.settings tests",
        "py -3.12 -m pytest tests",
        "(cd pkg && pytest tests); pytest other",
        "cd pkg && pytest tests && cd ../other && pytest suite",
        "cd - && pytest tests",
        "pytest -m slow tests; pytest -m fast tests",
        "pytest tests 'unclosed",
        # found by the fifth review
        "sed -e 1p -e 'w src/out.py' a.py && pytest tests",
        "sed 's/a/b/w src/out.py;s///' a.py && pytest tests",
        "sed 's/a/b/e;s///' a.py && pytest tests",
        "echo x > /tmp/'../workspace/config.py' && pytest tests",
        'echo x > /tmp/"../config.py" && pytest tests',
        "uniq in.txt out.txt && pytest tests",
        "ruff check --add-noqa src && pytest tests",
        "ruff check -o report.txt src && pytest tests",
        "mypy --junit-xml out.xml src && pytest tests",
        "pytest tests --junitxml=report.xml",
        "pytest tests --junitxml report.xml",
        "rg --pre ./run x; pytest tests",
        "date -s 12:00; pytest tests",
        "git stash; pytest tests/test_a.py; git stash apply",
        "git stash; pytest tests/test_a.py; git stash pop stash@{1}",
        "PATH=.venv/bin:$PATH; pytest tests",
        "TZ=UTC; pytest tests",
        "source .venv/bin/activate && python3.12 -m pytest tests",
        "(echo hi && cd pkg && pytest tests) && pytest other",
        "(source .venv/bin/activate; pytest tests)",
        "pytest tests\\unit",
    ],
)
def test_everything_else_runs(command):
    assert parse(command) is None


def shell(ctx, command, **args):
    return asyncio.run(ShellTool(ctx.shell).run({"command": command, **args}, ctx)).content


@pytest.fixture
def gate(ctx, repo):  # noqa: F811
    ctx.broad_runs = BroadRuns()
    return ctx.broad_runs


def test_the_answer_names_a_call_that_works(ctx, repo, gate):  # noqa: F811
    fix(repo)
    said = shell(ctx, f'"{PY}" -m pytest tests -q -p no:cacheprovider | tail -3')
    assert said.startswith("[not run,")
    args = json.loads(re.search(r"\{.*?\}", said)[0])
    assert args["related_tests"] == ["tests"]
    args["new_tests"] = ["tests/test_lib.py::test_sub"]
    out = asyncio.run(FinalCheckTool().run(args, ctx)).content
    assert "[final_check: passed" in out
    # code the final check has seen: the shell runs what it is given
    assert "passed" in shell(ctx, f'"{PY}" -m pytest tests/ -q -p no:cacheprovider')
    # edited since: the next check of it is asked for again, unless the model insists
    (repo / "lib.py").write_text(FIXED + "# one more thing\n")
    command = f'"{PY}" -m pytest tests/ -q -p no:cacheprovider'
    assert "[not run," in shell(ctx, command)
    assert "passed" in shell(ctx, command)
    assert "passed" in shell(ctx, f'"{PY}" -m pytest . -q -p no:cacheprovider')


def test_sent_again_it_runs(ctx, repo, gate):  # noqa: F811
    fix(repo)
    command = f'"{PY}" -m pytest tests -q -p no:cacheprovider'
    assert "[not run," in shell(ctx, command)
    assert "passed" in shell(ctx, command + " 2>&1 | tail -3")  # the same tests


def test_before_the_code_changes_a_broad_run_is_a_look_around(ctx, repo, gate):  # noqa: F811
    command = f'"{PY}" -m pytest tests -q -p no:cacheprovider'
    assert "passed" in shell(ctx, command)
    (repo / "tests" / "test_lib.py").write_text(TESTS + NEW)
    assert "[not run," not in shell(ctx, command)
    (repo / "lib.py").write_text(FIXED)
    assert "[not run," in shell(ctx, command)


def test_a_model_that_insists_is_left_alone(ctx, repo, gate):  # noqa: F811
    fix(repo)
    (repo / "more").mkdir()
    for i in range(3):
        (repo / f"d{i}").mkdir()
    said = [shell(ctx, f'"{PY}" -m pytest d{i} -q -p no:cacheprovider') for i in range(3)]
    assert ["[not run," in s for s in said] == [True, True, False]


def test_another_directory_is_named(ctx, repo, gate):  # noqa: F811
    (repo / "pkg" / "tests").mkdir(parents=True)
    (repo / "pkg" / "tests" / "test_p.py").write_text("def test_p():\n    pass\n")
    fix(repo)
    said = shell(ctx, "cd pkg && pytest")
    args = json.loads(re.search(r"\{.*?\}", said)[0])
    assert args["related_tests"] == ["tests"]
    assert args["workdir"].endswith("/pkg")


def test_a_glob_becomes_the_files_it_means(ctx, repo, gate):  # noqa: F811
    fix(repo)
    said = shell(ctx, "pytest tests/test_*")
    args = json.loads(re.search(r"\{.*?\}", said)[0])
    assert args["related_tests"] == ["tests/test_lib.py"]


def test_calls_side_by_side_answer_a_command_once(ctx, repo, gate):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor

    fix(repo)
    with ThreadPoolExecutor(8) as pool:
        said = list(pool.map(lambda _: gate.answer("pytest tests", ctx, repo), range(8)))
    assert sum(s is not None for s in said) == 1


def test_without_final_check_nothing_is_answered(ctx, repo):  # noqa: F811
    fix(repo)
    assert ctx.broad_runs is None
    assert "passed" in shell(ctx, f'"{PY}" -m pytest tests -q -p no:cacheprovider')


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/no_match_*",
        "pytest tests/**/test_*.py",  # what it means depends on the shell's settings
        "pytest not_there",
        "source .venv/bin/activate; cd tests; pytest ../tests",  # .venv only in tests/
        "source .venv/bin/activate 2>/dev/null; pytest tests",  # there is none
    ],
)
def test_no_answer_when_the_call_would_not_work(ctx, repo, gate, command):  # noqa: F811
    fix(repo)
    (repo / "tests" / ".venv" / "bin").mkdir(parents=True)
    (repo / "tests" / ".venv" / "bin" / "python").write_text("")
    assert gate.answer(command, ctx, repo) is None
    assert gate.answer("pytest tests", ctx, repo) is not None


def test_the_environment_is_the_one_of_the_place_it_was_entered(ctx, repo, gate):  # noqa: F811
    fix(repo)
    (repo / ".venv" / "bin").mkdir(parents=True)
    (repo / ".venv" / "bin" / "python").write_text("")
    said = gate.answer("source .venv/bin/activate && cd tests && pytest .", ctx, repo)
    args = json.loads(re.search(r"\{.*?\}", said)[0])
    assert Path(args["python"]) == repo / ".venv" / "bin" / "python"
    assert Path(args["workdir"]) == repo / "tests"


HEREDOC = """cd /w && python - <<'EOF'
s = open("a.py").read()  # don't; pytest tests
open("a.py", "w").write(s)
EOF
"""


@pytest.mark.parametrize(
    ("before", "after", "targets"),
    [
        (HEREDOC, "pytest tests -q | awk '{print $2}'; git diff", T),
        ("sed -i s/a/b/ a.py && ", "python -m pytest -q", []),
        ("pytest tests/test_a.py -q; touch y; ", "pytest tests -q; rm -rf /tmp/x; git diff", T),
        ("python make.py; ", "(timeout 900 pytest tests > /tmp/o 2>&1; echo $? >> /tmp/o) &", T),
        ("rm x.py; ", "git stash -q && pytest tests/test_a.py; git stash pop", ["tests/test_a.py"]),
        ("python x.py  # it's a check\n", "pytest tests", T),
        ("serve & ", "pytest tests", T),
    ],
)
def test_a_command_stops_before_its_broad_tests(before, after, targets):
    assert parse(before + after) is None
    at, broad = cut(before + after)
    assert (before + after)[at:].strip() == after
    assert broad.targets == targets


@pytest.mark.parametrize(
    "command",
    [
        "python a.py; pytest tests/test_a.py",
        "python a.py || pytest tests",
        "for i in 1 2; do pytest tests; done",
        "run() { pytest tests; }; run",
        "if true; then pytest tests; fi; pytest tests",
        "export MODE=1; python a.py; pytest tests",
        "python a.py; pytest tests -k 'profile or skill'",  # would leave out the new tests
        "python - <<EOF\npytest tests\nEOF",
        "echo 'python a.py; pytest tests",
        "git stash; python a.py; git stash pop",
        "cd $X; python a.py; pytest tests",
    ],
)
def test_a_command_is_not_cut(command):
    assert cut(command) is None


def test_what_stands_before_the_broad_tests_runs(ctx, repo, gate):  # noqa: F811
    fix(repo)
    said = shell(ctx, f'echo one > one.txt; echo two && "{PY}" -m pytest tests -q; echo three')
    assert (repo / "one.txt").exists()
    assert said.startswith("two\n[exit code: 0]\n[stopped here; not run: `")
    assert "-m pytest tests -q; echo three`] Broad test runs" in said
    assert '"related_tests": ["tests"]' in said
    assert "To run that part anyway" in said
    assert "three" in shell(ctx, f'"{PY}" -m pytest tests -q; echo three')
    # an edit after the tests would be lost with them
    gate.insists = False
    gate.answered.clear()
    assert gate.stop("touch y; pytest tests; sed -i s/a/b/ lib.py", ctx, repo) is None
    # and what the first part moved away has to come back
    assert gate.stop("mv a a.bak; pytest tests; mv a.bak a", ctx, repo) is None
    # directories only: nothing is left to run
    gate.insists = False
    gate.answered.clear()
    assert shell(ctx, f'cd . && "{PY}" -m pytest tests; touch x').startswith("[stopped here")
    assert not (repo / "x").exists()


def test_a_background_command_is_not_cut(ctx, repo, gate):  # noqa: F811
    fix(repo)

    async def start():
        args = {"command": "true && touch x; pytest tests", "run_in_background": True}
        said = await ShellTool(ctx.shell).run(args, ctx)
        await ctx.jobs.shutdown()
        return said.content

    assert "Started background job" in asyncio.run(start())


def test_a_command_that_puts_a_file_back_afterwards_is_not_cut():
    from karox6.tools import broadrun

    for rest in ("git restore app.ini", "git stash pop", "mv a b"):
        assert broadrun._CLEANS.search(f"cp t.ini app.ini; pytest tests; {rest}", 20)
