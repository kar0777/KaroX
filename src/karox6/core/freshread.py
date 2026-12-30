"""A fresh read before a run that built something new finishes (``--fresh-read``, off).

The same model that wrote a wrong line usually repeats the mistake in its own check: it
adds refunds in the page and again in the script that verifies the page. Asked once more
with nothing but the task and the finished files, it finds such lines in one request. So
when the run made new files (not edits to an existing project, where such a reader found 1
of 12 faults: PROGRESS, spec3), one request without tools follows the final answer, and
what it reports goes back to the agent once, as claims to check, not as orders.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import stat
from pathlib import Path

MIN_CHARS = 3_000  # less than this is no build worth a second reading
MAX_CHARS = 160_000  # of all files together, after long data is cut
MAX_SECONDS = 420.0
MIN_STEPS_LEFT = 5  # steps the run must still have
MIN_LEFT_S = 600.0  # time the run must still have: the reading and the repair
LONG_LINE = 1_500
EARLY_TRIES = 3  # how often a page that breaks off is opened before the end
DATA_RUN = 40  # rows of one shape after which the rest is counted, not shown
MAX_BYTES = 4_000_000  # of the files on disk
MAX_ENTRIES = 5_000  # files and folders looked at
_SKIP = """node_modules __pycache__ venv env virtualenv dist build out target vendor coverage
htmlcov playwright-report test-results"""
SKIP_DIRS = frozenset(_SKIP.split())
_CODE = re.compile(r";|=>|\b(?:function|return|if|for|while|def|class)\b")
_SOURCE = """.html .htm .css .js .mjs .cjs .ts .tsx .jsx .vue .svelte .py .go .rs .java .kt .cs
.c .h .cpp .hpp .rb .php .swift .sh .ps1 .sql"""
SOURCE = frozenset(_SOURCE.split())

SYSTEM = (
    "You read finished code against the task it was written for. You did not write it and you "
    "see only the task and the files."
)
ASK = """Read the code against the task, sentence by sentence, and find where it does something else than the task says. For each stated rule follow one concrete example through the code: which values go in, what comes out. Report only faults a user would see, each with the rule broken, the function, the example, what happens and what should happen. Do not report style, taste, missing extras or things that merely could be better. Lines marked [cut by the reader: ...] stand for data left out here, they are no fault. At most 6 faults, the most certain first. If there are none, reply with exactly: NO FAULTS"""  # noqa: E501

NOTICE = (
    "Before you finish: a fresh reader saw only the task and your files, not your reasoning or "
    "your checks, and claims the faults below. Some claims may be wrong. Compare each with the "
    "words of the task and with what the code really does, using an expected value worked out "
    "from the task by hand (your own check may hold the same mistake as the code). Fix the ones "
    "that are true, leave the rest, check the result once and finish.\n\n"
)

# the same while the agent begins to test (--fresh-early)
EARLY = (
    "While you test: a fresh reader saw only the task and your files as they were when you began "
    "to test, not your reasoning, and claims the faults below. Some claims may be wrong, and some "
    "you may have mended since. Compare each with the "
    "words of the task and with what the code really does, using an expected value worked out "
    "from the task by hand. Fix the true ones together now, leave the rest, then go on with "
    "your test.\n\n"
)


def listing(workspace: Path, ignore: tuple[str, ...] = ()) -> dict[str, int] | None:
    """The source files of the workspace with their size (real files only, no links; the
    folders in ``ignore`` left out); None for a tree too big to be something new."""
    found: dict[str, int] = {}
    seen = 0
    for folder, folders, names in os.walk(workspace):
        here = Path(folder)
        if "pyvenv.cfg" in names:
            folders.clear()
            continue
        folders[:] = [
            d
            for d in folders
            if not d.startswith(".")
            and d not in SKIP_DIRS
            and (here / d).relative_to(workspace).as_posix() not in ignore
        ]
        seen += len(names) + len(folders)
        if seen > MAX_ENTRIES:
            return None
        for name in names:
            path = here / name
            if path.suffix.lower() not in SOURCE or name.startswith(".") or ".min." in name:
                continue
            with contextlib.suppress(OSError):
                at = path.lstat()
                if stat.S_ISREG(at.st_mode):
                    found[path.relative_to(workspace).as_posix()] = at.st_size
    return found


def new_sources(
    workspace: Path, before: dict[str, int] | None, now: dict[str, int] | None
) -> dict[str, str]:
    """The files of something built from nothing, by name; empty when there was source code
    before: the reader does not see it and would misjudge what was added to it."""
    if before is None or before or not now or sum(now.values()) > MAX_BYTES:
        return {}
    made: dict[str, str] = {}
    whole = 0
    for name in sorted(now):
        with contextlib.suppress(OSError, UnicodeDecodeError):
            text = (workspace / name).read_text(encoding="utf-8")
            whole += len(text)
            made[name] = cut_data(text)
    size = sum(len(text) for text in made.values())
    return made if whole >= MIN_CHARS and size <= MAX_CHARS else {}


def keep(workspace: Path, names: list[str], folder: Path) -> None:
    """Copies of the files as they are now, under the session's folder."""
    for name in names:
        with contextlib.suppress(OSError):
            target = folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(workspace / name, target)


def cut_data(text: str) -> str:
    """``text`` without its bulk data: a long line that holds no code to speak of is
    shortened in the middle, and of many rows of one shape (a table) the first few stay."""
    out: list[str] = []
    shape, run, hidden = "", 0, 0
    for line in text.splitlines():
        now = _shape(line)
        if now and now == shape:
            run += 1
        else:
            if hidden:
                out.append(f"[cut by the reader: {hidden} more rows like these]")
            shape, run, hidden = now, 1, 0
        if now and run > DATA_RUN:
            hidden += 1
            continue
        if len(line) > LONG_LINE and len(_CODE.findall(line)) <= 3:
            cut = len(line) - LONG_LINE
            head, tail = line[: LONG_LINE - 300], line[-300:]
            out.append(f"{head} [cut by the reader: {cut} characters of data] {tail}")
        else:
            out.append(line)
    if hidden:
        out.append(f"[cut by the reader: {hidden} more rows like these]")
    return "\n".join(out)


def _shape(line: str) -> str:
    """What rows of one table have in common; empty for a line that is no data row."""
    row = re.sub(r'"[^"]*"', "s", line.strip())
    if (
        row.count(",") < 3
        or not re.search(r"\d", row)
        or re.search(r"[;=]|\breturn\b|\w\s*\(", row)
    ):
        return ""
    return f"{row[:1] if not row[:1].isalnum() else 'w'}{row.count(',')}"


def prompt(task: list[str], files: dict[str, str]) -> str:
    said = "\n\n".join(part.strip() for part in task if part.strip())
    shown = "\n\n".join(f"# File {name}\n{text}" for name, text in files.items())
    return f"{ASK}\n\n# Task\n{said}\n\n{shown}"


def claims(reply: str, none: str = "no faults") -> str:
    """The reader's report, or nothing when it says ``none``: alone on the first or last
    line, as some explain beside it what they checked."""
    text = reply.strip()
    for line in text.splitlines()[:1] + text.splitlines()[-1:]:
        if re.fullmatch(rf"[\W_]*{none}[\W_]*", line, re.IGNORECASE):
            return ""
    if len(text) > 12_000:
        return text[:12_000] + "\n[the report was longer: its end is left out here]"
    return text
