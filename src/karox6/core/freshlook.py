"""A look at pictures of a newly built page before the run finishes (``--fresh-look``, off).

The model that built a page looks where it expects something. Shown the same page as three
pictures (a desktop window, the dark theme, a phone), with the task and without its own
history, it names what a visitor sees at once: an icon 400 px wide, a total without a
number, a text cut off by its field. Its claims go back to the agent together with those of
the fresh read (core/freshread.py), as claims to check: small things are misread in a
picture, pips on a playing card for example.

A repair can break what stood next to it (rows moved down, the lines between them stayed),
and the agent looks only at the spot it changed. So after the repair the same pictures are
taken again and compared with the first ones, once.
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
    "Before you finish: someone who saw only the task and the attached pictures of your page, "
    "not the code, claims the faults below. Some claims are wrong: small things are easily "
    "misread in a picture. Give each one look, all in one step where you can: the attached "
    "picture, and page_screenshot with `region` when the place is too small in it (`dark` and "
    "`width` as named). What you do not see there is no fault: drop it without measuring "
    "further. Fix the rest at its cause and look at what stands beside it, too: what you move "
    "may leave its lines, headings or neighbours behind. Then finish.\n\n"
)
# the same while the agent begins to test (--fresh-early)
EARLY = NOTICE.replace("Before you finish: someone", "While you test: someone").replace(
    "Then finish.", "Then go on with your test."
)
COMPARE = """A finished page, made for the task below, was repaired. For each view you see two pictures: first BEFORE, then AFTER the repair. Compare them place by place: what is worse in AFTER than in BEFORE? Something moved away from what it belongs to, lines or arrows that no longer meet their boxes, headings that no longer stand over their columns, a new overlap, a new cut-off text, something gone, something new that is out of place. Report only what you can point at in the AFTER picture, each with: which view, where, how it was before, how it is now. What became better is of no interest, and content that differs because the page draws it by chance or by the clock is no fault. At most 5, the worst first. If nothing is worse, reply with exactly: NOTHING"""  # noqa: E501

WORSE = (
    "Your last changes may have broken something beside what they fixed: someone who compared "
    "pictures of the page from before and after them claims the points below. Some may be "
    "wrong. The pictures from after your changes are attached. Give each point one look; "
    "mend what is true without undoing what you fixed, drop the rest and finish.\n\n"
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


def compare_prompt(task: list[str], said: list[str]) -> str:
    asked = "\n\n".join(part.strip() for part in task if part.strip())
    order = "\n".join(
        f"Picture {2 * number - 1}: BEFORE, picture {2 * number}: AFTER ({text})"
        for number, text in enumerate(said, 1)
    )
    return f"{COMPARE}\n\n{order}\n\n# Task\n{asked}"


def claims(reply: str) -> str:
    """The report, or nothing when nothing was found."""
    text = reply.strip()
    # the word alone on the first or last line; some explain beside it what they compared
    for line in text.splitlines()[:1] + text.splitlines()[-1:]:
        if re.fullmatch(r"[\W_]*nothing[\W_]*", line, re.IGNORECASE):
            return ""
    return text[:8_000]
