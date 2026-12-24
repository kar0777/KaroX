"""A look at pictures of a newly built page before the run finishes (``--fresh-look``, off).

The model that built a page looks where it expects something. Shown the same page as three
pictures (a desktop window, the dark theme, a phone), with the task and without its own
history, it names what a visitor sees at once: an icon 400 px wide, a total without a
number, a text cut off by its field. Its claims go back to the agent together with those of
the fresh read (core/freshread.py), as claims to check: small things are misread in a
picture, pips on a playing card for example.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath

from karox6.tools.browser import Shot

WAIT_MS = 2_000  # how long the page runs before each picture
VIEWS = (
    (Shot(1400, 900, whole=True), "desktop, 1400 px wide, the whole page"),
    (Shot(1400, 900, dark=True, whole=True), "the same with the system set to dark"),
    (Shot(375, 740, whole=True), "a phone, 375 px wide, the whole page"),
)

SYSTEM = "You look at pictures of a finished page. You did not build it."
ASK = """These are pictures of a finished page, made for the task below. Look at every part of every picture the way a demanding customer does at the first opening: is anything cut off, overlapping, unreadable, empty that should show a value, far too big or small, out of line, in the wrong place, missing from what the task asks to be seen, or broken in the dark or the narrow picture? Report only what you can point at in a picture, each with: which picture, where in it, what is wrong, what it should look like. No taste, no ideas for extras. Do not count small marks and do not measure in pixels: the pictures reach you scaled down. A picture that ends at its lower edge in the middle of the page is no fault. At most 6, the worst first. If there is nothing, reply with exactly: NOTHING"""  # noqa: E501

NOTICE = (
    "Before you finish: someone who saw only the task and pictures of your page (1400 px "
    "wide; the same with the system set to dark; 375 px wide), not the code, claims the "
    "faults below. Some claims may be wrong: small things are easily misread in a picture. "
    "For each one look at that place of the page yourself, in the size and theme named, "
    "before you change anything. Fix the ones that are true at their cause, leave the rest, "
    "look once more at what you changed and finish.\n\n"
)


def page_of(names: list[str]) -> str | None:
    """The page to look at among newly built files: the only .html file, else the
    index.html nearest to the top; None when there is none."""
    pages = [n for n in names if PurePosixPath(n).suffix.lower() in (".html", ".htm")]
    if len(pages) == 1:
        return pages[0]
    starts = [n for n in pages if PurePosixPath(n).name.lower() in ("index.html", "index.htm")]
    return min(starts, key=lambda n: (n.count("/"), n), default=None)


def views(files: dict[str, str]) -> list[tuple[Shot, str]]:
    """The pictures worth taking: the dark one only when the files have a dark theme."""
    dark = any("prefers-color-scheme" in text for text in files.values())
    return [(shot, said) for shot, said in VIEWS if dark or not shot.dark]


def prompt(task: list[str], said: list[str]) -> str:
    asked = "\n\n".join(part.strip() for part in task if part.strip())
    order = "\n".join(f"Picture {number}: {text}" for number, text in enumerate(said, 1))
    return f"{ASK}\n\n{order}\n\n# Task\n{asked}"


def claims(reply: str) -> str:
    """The report, or nothing when nothing was found."""
    text = reply.strip()
    if not text or re.fullmatch(r"[\W_]*nothing[\W_]*", text, re.IGNORECASE):
        return ""
    return text[:8_000]
