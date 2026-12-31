"""Pictures of the screen on macOS and Linux: the system's own screenshot tool."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from karox6.tools.png import ScreenError, png_size
from karox6.tools.shot import PNG_LIMIT, Shot, _smaller, fits


def _posix_capture(query: str | None, max_width: int) -> Shot:
    if query is not None:
        raise ScreenError(
            f"capturing one window by title is not supported on this platform ({sys.platform}); "
            "call screenshot without 'window' for the whole screen"
        )
    with tempfile.TemporaryDirectory(prefix="karox-screen-") as tmp:
        path = Path(tmp) / "screen.png"
        if sys.platform == "darwin":
            command, what = ["screencapture", "-x", "-t", "png", str(path)], "the main display"
        elif shutil.which("grim"):  # Wayland
            command, what = ["grim", str(path)], "the screen"
        elif shutil.which("import"):  # ImageMagick on X11
            command, what = ["import", "-window", "root", str(path)], "the screen"
        else:
            raise ScreenError(
                "no screenshot tool found: install grim (Wayland) or ImageMagick (X11)"
            )
        _run(command)
        if not path.is_file():
            raise ScreenError(
                f"{command[0]} saved no image (on macOS, allow Screen Recording for the "
                "terminal that runs KaroX)"
            )
        png = path.read_bytes()
        full_w, full_h = width, height = png_size(png)
        target = min(max_width, width)
        for attempt in range(5):  # bounded: a resizer could ignore the size asked for
            if width <= target:
                if fits(png, width):
                    break
                target = _smaller(width, len(png))
            out = Path(tmp) / f"small{attempt}.png"
            _resize(path, out, target)
            png = out.read_bytes()
            width, height = png_size(png)
        return Shot(png, width, height, f"{what} ({full_w}x{full_h} px)")


def _resize(source: Path, out: Path, width: int) -> None:
    if sys.platform == "darwin":
        command = ["sips", "--resampleWidth", str(width), str(source), "--out", str(out)]
    elif tool := shutil.which("magick") or shutil.which("convert"):
        command = [tool, str(source), "-resize", f"{width}x", str(out)]
    else:
        raise ScreenError(
            f"the screenshot is wider than {width} px or over {PNG_LIMIT // 1000} KB and "
            "there is nothing to shrink it with: install ImageMagick"
        )
    _run(command)


def _run(command: list[str]) -> None:
    try:
        done = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScreenError(f"{command[0]} failed: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()[-400:]
        raise ScreenError(f"{command[0]} exited with code {done.returncode}: {detail}")
