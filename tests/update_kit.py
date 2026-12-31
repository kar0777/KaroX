"""A project in a git repository that `karox update` can install."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = '''"""In-tree PEP 517 backend of the test project: a plain zip of src/karox6."""
import base64, hashlib, re, zipfile
from pathlib import Path


def _version():
    text = Path("src/karox6/__init__.py").read_text(encoding="utf-8")
    return re.search(r'__version__ = "([^"]+)"', text).group(1)


def get_requires_for_build_wheel(config_settings=None):
    return []


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    version = _version()
    name = f"karox6-{version}-py3-none-any.whl"
    info = f"karox6-{version}.dist-info"
    files = {}
    for path in sorted(Path("src").rglob("*.py")):
        files[path.relative_to("src").as_posix()] = path.read_bytes()
    files[f"{info}/METADATA"] = (
        f"Metadata-Version: 2.1\\nName: karox6\\nVersion: {version}\\n"
    ).encode()
    files[f"{info}/WHEEL"] = (
        b"Wheel-Version: 1.0\\nGenerator: test\\nRoot-Is-Purelib: true\\nTag: py3-none-any\\n"
    )
    files[f"{info}/entry_points.txt"] = Path("entry_points.txt").read_bytes()
    record = []
    with zipfile.ZipFile(Path(wheel_directory) / name, "w") as archive:
        for arc, data in files.items():
            archive.writestr(arc, data)
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
            record.append(f"{arc},sha256={digest.decode()},{len(data)}")
        record.append(f"{info}/RECORD,,")
        archive.writestr(f"{info}/RECORD", "\\n".join(record) + "\\n")
    return name
'''
CLI = """import sys, time
from karox6 import __version__


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["sleep"]:
        print("sleeping", flush=True)
        time.sleep(float(argv[1]))
        return 0
    print(f"karox {__version__}")
    return 0
"""
PYPROJECT = """[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]

[project]
name = "karox6"
dynamic = ["version"]
"""
ENTRY_POINTS = "[console_scripts]\nkarox = karox6.cli:main\n"
LEGACY_ENTRY_POINTS = ENTRY_POINTS + "karox6 = karox6.cli:main\n"


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    ).stdout


def commit(repo: Path, message: str, *, version: str | None = None, cli: str = CLI) -> str:
    pkg = repo / "src" / "karox6"
    pkg.mkdir(parents=True, exist_ok=True)
    if version is not None:
        (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (pkg / "cli.py").write_text(cli, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    """A git repository with the stand-in project, and a venv to update."""
    root = tmp_path_factory.mktemp("update")
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "karox6/main")
    (repo / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    (repo / "backend.py").write_text(BACKEND, encoding="utf-8")
    (repo / "entry_points.txt").write_text(LEGACY_ENTRY_POINTS, encoding="utf-8")
    commit(repo, "first", version="1.0.dev1")
    venv = root / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", str(venv)],
        check=True,
        capture_output=True,
        stdin=subprocess.DEVNULL,
    )
    scripts = venv / ("Scripts" if sys.platform == "win32" else "bin")
    python = scripts / ("python.exe" if sys.platform == "win32" else "python")
    return repo, str(python)


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIP_NO_INDEX", "1")  # pip must never reach for the network here
    monkeypatch.setenv("PIP_DISABLE_PIP_VERSION_CHECK", "1")
    monkeypatch.delenv("PIP_REQUIRE_VIRTUALENV", raising=False)
