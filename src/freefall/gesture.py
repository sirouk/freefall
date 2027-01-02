"""Shared single-use gesture grammar for guarded desktop sessions."""

from __future__ import annotations

from .commands import Command, format_command, parse_line, quote
from .types import Frame

# Native clients send a heartbeat even on a still picture. Don't use a
# stalled stream, even if the person has just approved the action.
MAX_AGE_S = 3.0
# No clipboard chords or arbitrary key codes.
NAVIGATION_KEYS = {
    "press " + key
    for key in (
        "return",
        "tab",
        "escape",
        "up",
        "down",
        "left",
        "right",
        "home",
        "end",
        "pageup",
        "pagedown",
        "delete",
        "space",
    )
}


def parse_gesture(line: str, frame: Frame) -> Command | None:
    """Accept one direct gesture. No planner lines, held input, hidden line breaks or trailing prose."""
    if not isinstance(line, str) or not line.isprintable() or len(line) > 4096:
        return None
    cmd = parse_line(line, width=frame.width, height=frame.height)
    if not isinstance(cmd, Command):
        return None
    if cmd.verb == "type":
        if cmd.args["text"].isprintable() and line == "type " + quote(cmd.args["text"]):
            return cmd
    elif cmd.verb == "press":
        if line in NAVIGATION_KEYS:
            return cmd
    elif cmd.verb == "click":
        canonical = format_command(cmd)
        if line in (canonical, canonical.removesuffix(" left")):
            return cmd
    elif cmd.verb in ("move", "double", "drag", "scroll") and line == format_command(cmd):
        if cmd.verb != "scroll" or max(abs(cmd.args["dx"]), abs(cmd.args["dy"])) <= 99999:
            return cmd
    return None
