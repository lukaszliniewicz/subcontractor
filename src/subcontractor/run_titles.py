"""Name runs, so that people can tell them apart in a list."""

from __future__ import annotations

import re

MAX_TITLE_CHARS = 80
# How much of the task is kept with a run, to be read on the dashboard.
MAX_TASK_CHARS = 20_000
_LEADING_MARKS = re.compile(r"^[\s#>*\-]+")


def run_title(title: str | None, task: str) -> str:
    """Return the caller's title, or else the first line of text in the task."""
    for line in (*(title or "").splitlines(), *task.splitlines()):
        text = " ".join(_LEADING_MARKS.sub("", line).split())
        if not text:
            continue
        if len(text) <= MAX_TITLE_CHARS:
            return text
        cut = text[: MAX_TITLE_CHARS - 1]
        whole_words = cut.rpartition(" ")[0]
        # One very long word (a path, say) is cut where it is.
        return f"{(whole_words or cut).rstrip(' ,;:.')}…"
    return ""
