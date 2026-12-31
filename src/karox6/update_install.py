"""Build the new wheel, prove it starts, install it over a running KaroX."""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import sys
import time
import zipfile
from pathlib import Path

from karox6.update_process import UpdateError, _run, _same_python, _tail
from karox6.update_version import _VERSION_LINE


def _installer(python: str) -> tuple[list[str], list[str]]:
    """(build a wheel, install) commands for ``python``'s environment: its own pip, or uv
    for an environment made without pip (``uv tool install karox6``)."""
    if _run([python, "-m", "pip", "--version"], timeout=60).returncode == 0:
        return (
            [python, "-m", "pip", "wheel", "--disable-pip-version-check", "--no-deps", "-w"],
            [python, "-m", "pip", "install", "--disable-pip-version-check"],
        )
    uv = shutil.which("uv")
    if uv:
        return [uv, "build", "--wheel", "--out-dir"], [uv, "pip", "install", "--python", python]
    raise UpdateError(
        f"{python} has no pip and uv is not on PATH; run `{python} -m ensurepip` (or install "
        "uv) and `karox update` again"
    )


def _build_wheel(python: str, repo: Path, dist: Path) -> Path:
    build, _install_cmd = _installer(python)
    proc = _run([*build, str(dist), str(repo)], timeout=900)
    wheels = sorted(dist.glob("karox6-*.whl"))
    if proc.returncode != 0 or not wheels:
        raise UpdateError("building the wheel failed:\n" + _tail(proc))
    return wheels[-1]


def _check_wheel(python: str, wheel: Path, version: str, scratch: Path) -> list[str]:
    """The wheel holds the expected version and starts; returns its requirements."""
    try:
        with zipfile.ZipFile(wheel) as archive:
            init = archive.read("karox6/__init__.py").decode("utf-8")
            meta_name = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
            metadata = archive.read(meta_name).decode("utf-8")
    except (OSError, KeyError, StopIteration, zipfile.BadZipFile) as exc:
        raise UpdateError(f"the built wheel {wheel.name} is not usable: {exc}") from exc
    match = _VERSION_LINE.search(init)
    if match is None or match.group(1) != version:
        raise UpdateError(f"the built wheel {wheel.name} does not hold KaroX {version}")
    _build, install = _installer(python)
    proc = _run([*install, "--no-deps", "--target", str(scratch), str(wheel)], timeout=300)
    if proc.returncode != 0:
        raise UpdateError("unpacking the new build failed:\n" + _tail(proc))
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); import karox6.cli as c; "
        "raise SystemExit(c.main(['--version']))"
    )
    proc = _run([python, "-I", "-c", probe, str(scratch)], timeout=120)
    if proc.returncode != 0 or version not in proc.stdout:
        raise UpdateError("the new build does not start (`karox --version`):\n" + _tail(proc))
    return [
        line.split(":", 1)[1].strip()
        for line in metadata.splitlines()
        if line.startswith("Requires-Dist:") and "extra ==" not in line
    ]


def _install(python: str, wheel: Path, requires: list[str]) -> None:
    _build, pip = _installer(python)
    if requires:
        proc = _run([*pip, *requires], timeout=900)
        if proc.returncode != 0:
            raise UpdateError(
                "installing the dependencies failed (KaroX itself was not changed):\n" + _tail(proc)
            )
    moved = _move_launchers(python, wheel)
    try:
        proc = _run([*pip, "--force-reinstall", "--no-deps", str(wheel)], timeout=900)
    except BaseException:  # it took too long, or the user stopped it
        _restore_launchers(moved)
        raise
    if proc.returncode != 0:
        _restore_launchers(moved)
        raise UpdateError(
            "installing the new build failed (the installed KaroX was kept):\n" + _tail(proc)
        )
    for old in moved.values():
        with contextlib.suppress(OSError):
            old.unlink()  # works for launchers that were not running


def _scripts_dir(python: str) -> Path:
    if _same_python(python):
        import sysconfig

        return Path(sysconfig.get_path("scripts"))
    proc = _run([python, "-c", "import sysconfig; print(sysconfig.get_path('scripts'))"])
    return Path(proc.stdout.strip())


def _launcher_names(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        name = next((n for n in archive.namelist() if n.endswith("entry_points.txt")), None)
        text = archive.read(name).decode("utf-8") if name else ""
    names: list[str] = []
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line
        elif section == "[console_scripts]" and "=" in line:
            names.append(line.split("=", 1)[0].strip())
    return names


def _move_launchers(python: str, wheel: Path) -> dict[Path, Path]:
    """Windows: rename the ``.exe`` launchers out of pip's way (a running one cannot be
    overwritten or deleted, but it can be renamed). Returns {original: moved}."""
    if sys.platform != "win32":
        return {}
    scripts = _scripts_dir(python)
    moved: dict[Path, Path] = {}
    stamp = f"{os.getpid()}-{int(time.time())}"
    for name in sorted(set(_launcher_names(wheel)) | {"karox6"}):
        exe = scripts / f"{name}.exe"
        if exe.exists():
            target = scripts / f"{name}.exe.{stamp}.old"
            try:
                exe.rename(target)
            except OSError:
                continue
            moved[exe] = target
    return moved


def _restore_launchers(moved: dict[Path, Path]) -> None:
    for exe, old in moved.items():
        # A partial exe pip managed to write before failing must not shadow the good
        # launcher that was moved aside — remove it, then restore unconditionally.
        with contextlib.suppress(OSError):
            exe.unlink()
        with contextlib.suppress(OSError):
            old.rename(exe)


def _cleanup_old_launchers(python: str | None = None) -> None:
    """Delete launchers an earlier update moved aside (those still running stay)."""
    if sys.platform != "win32":
        return
    with contextlib.suppress(OSError):
        for old in _scripts_dir(python or sys.executable).glob("karox*.exe.*.old"):
            if re.fullmatch(r"karox6?\.exe\.\d+-\d+\.old", old.name):
                with contextlib.suppress(OSError):
                    old.unlink()
