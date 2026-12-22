"""KaroX's answer to a broad test run when final_check is offered."""

import asyncio
import json
import re

import pytest
from tests.test_finalcheck import FIXED, NEW, PY, TESTS, fix, git, repo  # noqa: F401

from karox6.tools.broadrun import BroadRuns, parse
from karox6.tools.finalcheck import FinalCheckTool
from karox6.tools.shell import ShellTool


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("pytest", {"related_tests": []}),
        ("python -m pytest tests -q 2>&1 | tail -8", {"related_tests": ["tests"]}),
        ('pytest tests/ -q &> out.txt; echo "exit: $?"', {"related_tests": ["tests"]}),
        (
            "timeout 900 pytest pkg/tests other -q | grep -E 'FAILED|passed' | head",
            {"related_tests": ["pkg/tests", "other"]},
        ),
        ("pytest a/test_a.py b/test_b.py c/test_c.py", {"related_tests": 3}),
        (
            'python3 -m pytest -m "not slow" tests',
            {"related_tests": ["tests"], "pytest_args": ["-m", "not slow"], "python": "python3"},
        ),
        ("uv run pytest tests", {"related_tests": ["tests"], "python": "uv run python"}),
        (
            ".venv/bin/python -m pytest -n 4 --tb short tests",
            {"related_tests": ["tests"], "python": ".venv/bin/python"},
        ),
        ("PYTHONPATH=src pytest --tb=short tests -x", {"related_tests": ["tests"]}),
        (
            "pytest tests -q 2>&1 | tail -4; git diff --stat; ruff check src",
            {"related_tests": ["tests"]},
        ),
        (
            "(timeout 900 python -m pytest tests -q | tail -8); mypy src",
            {"related_tests": ["tests"]},
        ),
        ('T="a.py b.py"; pytest $T other', {"related_tests": ["other", "..."]}),
        ("pytest $(grep -l 'x|y' tests/*.py | tr '\\n' ' ') -q", {"related_tests": ["..."]}),
        ("pytest tests; pytest other", {"related_tests": ["tests", "other"]}),
        ("pytest tests | tail -1; rm -f /tmp/a.txt", {"related_tests": ["tests"]}),
        # the comparison final_check makes, whatever its size
        (
            "pytest tests/test_a.py -q | tail -2; git stash -q; pytest tests/test_a.py -q; "
            "git stash pop -q && git status --short",
            {"related_tests": ["tests/test_a.py"]},
        ),
    ],
)
def test_broad_runs_are_recognised(command, args):
    found = parse(command)
    assert found is not None
    if args["related_tests"] == 3:
        assert len(found[1]["related_tests"]) == 3
    else:
        assert found[1] == args


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/test_a.py",
        "pytest tests/test_a.py tests/test_b.py -q",
        "pytest tests/test_a.py::test_x",
        "pytest tests -k name",
        "pytest --version",
        "pytest tests --collect-only -q",
        "ls tests | head",
        "grep -rn pytest pyproject.toml",
        "python -m unittest discover tests",
        "tox -e py312",
        "git stash; git stash pop",
        "sed -i s/a/b/ lib.py && pytest tests",
        "ruff check --fix src; pytest tests",
        "git checkout lib.py; pytest tests",
        "rm -rf build && pytest tests",
        "rm -rf /tmp/../testbed; pytest tests",
        "pytest $(touch x; ls tests) tests",
        "pytest `ls tests`",
        "pytest tests && git commit -am x",
        "python setup.py build && pytest tests",
        "cat <<'EOF' > x.py\npytest tests\nEOF",
        "",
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
    # after the final check the shell runs what it is given
    assert "passed" in shell(ctx, f'"{PY}" -m pytest tests/ -q -p no:cacheprovider')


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


def test_without_final_check_nothing_is_answered(ctx, repo):  # noqa: F811
    fix(repo)
    assert ctx.broad_runs is None
    assert "passed" in shell(ctx, f'"{PY}" -m pytest tests -q -p no:cacheprovider')
