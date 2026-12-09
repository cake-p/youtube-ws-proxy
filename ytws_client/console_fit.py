# Fit console lines to the terminal width without breaking ANSI colour sequences.

import re

_ANSI_RE = re.compile(r"(\x1b\[[0-9;]*[A-Za-z])")
_RESET = "\x1b[0m"
ELLIPSIS = "…"
MIN_WIDTH = 20


def visible_len(text):
    return len(_ANSI_RE.sub("", text))


def clip_line(text, width):
    """Cut `text` to `width` visible characters; ANSI sequences are kept and closed with a reset."""
    width = max(width, MIN_WIDTH)
    if visible_len(text) <= width:
        return text
    room = width - len(ELLIPSIS)
    out = []
    styled = False
    for part in _ANSI_RE.split(text):
        if _ANSI_RE.fullmatch(part):
            out.append(part)
            styled = part != _RESET
        elif room > 0:
            out.append(part[:room])
            room -= len(part[:room])
    out.append(ELLIPSIS)
    if styled:
        out.append(_RESET)
    return "".join(out)


def wrap_line(text, width, sep=" | "):
    """Split an info line at `sep` into lines no wider than `width`; a colour carries over.

    A single segment that is still too wide is clipped.
    """
    width = max(width, MIN_WIDTH)
    if visible_len(text) <= width:
        return [text]
    lines, current, current_len, active = [], "", 0, ""
    for index, segment in enumerate(text.split(sep)):
        seg_len = visible_len(segment)
        joiner = sep if current else ""
        if current and current_len + len(joiner) + seg_len > width:
            lines.append(current + (_RESET if active else ""))
            current, current_len, joiner = active, 0, ""
        current += joiner + segment
        current_len += len(joiner) + seg_len
        for code in _ANSI_RE.findall(segment):
            active = "" if code == _RESET else code
    lines.append(current)
    return [clip_line(line, width) for line in lines]
