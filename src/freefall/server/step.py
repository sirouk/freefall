"""Single-use, app-bound local control. An input receipt is not proof of its effect."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import math
from dataclasses import dataclass
from typing import Callable

from .. import STEP_VERSION as STEP_VERSION
from ..commands import Command, format_command, parse_line, quote
from ..platforms import resolve_platform
from .session import NoModel

# Native clients send a heartbeat even on a still picture. Don't use a
# stalled stream, even if the person has just approved the action.
MAX_AGE_S = 3.0
# In particular, no clipboard chords. Text follows the client's normal
# verified-field path and never becomes a sequence of arbitrary key codes.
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


def _eligible(s) -> bool:
    return (
        s.owner
        and ipaddress.ip_address(s.ws.remote_address[0]).is_loopback
        and s.private_capture
        and s.mode in ("dry-run", "background", "drive")
        and (s.mode != "drive" or s.consent)
        and s.confirmations
        and s.cfg.decider == "local"
        and s.cfg.gate_profile == "main"
        and not s.cfg.pointer
        and s.live is None
        and not s._live_starting
        and not s.stopping
        and not s.closing
        and not s.guard_tripped()
    )


def _usable(s, frame) -> bool:
    if frame is None or not frame.meta.get("meta_received"):
        return False
    captured = frame.meta.get("captured")
    scale = frame.meta.get("scale")
    windows = frame.meta.get("windows")
    return (
        s.frame_hold(frame) is None
        and s.fresh_after is None
        and s.step_pending_cmd is None
        and type(windows) is int
        and windows == 1
        and type(scale) in (int, float)
        and math.isfinite(scale)
        and scale > 0
        and captured is not None
        and (s.step_after is None or captured > s.step_after)
        and (frame.meta["client_ts"] - captured) + (s.clock.now() - frame.t) <= MAX_AGE_S
    )


def _geometry(frame):
    return (frame.width, frame.height, *(frame.meta.get(k) for k in ("display", "scale", "region", "windows")))


@dataclass(frozen=True)
class Observation:
    seq: int
    sha256: str
    geometry: tuple
    changes: int
    generation: int
    serial: int
    target: str
    mode: str

    def same_mapping(self, frame) -> bool:
        return self.geometry == _geometry(frame)

    def matches(self, s, frame) -> bool:
        # A later heartbeat is fine. A change and a change back, a privacy
        # hold, a moved window or another command invalidates the observation.
        return (
            _eligible(s)
            and _usable(s, frame)
            and s.step_observation is self
            and not s.held
            and not s.state.get("held")
            and self.mode == s.mode
            and self.target == s.target_app
            and self.generation == s._frame_generation
            and self.changes == s.ring.changes
            and frame.seq >= self.seq
            and self.same_mapping(frame)
            and self.sha256 == hashlib.sha256(frame.jpeg).hexdigest()
        )


def _observe(s, frame, *, peek=False):
    digest = hashlib.sha256(frame.jpeg).hexdigest()
    if not peek:
        s.step_observation = Observation(
            frame.seq, digest, _geometry(frame), s.ring.changes, s._frame_generation, s.serial, s.target_app, s.mode
        )
    return dict(
        session=s.id,
        seq=frame.seq,
        sha256=digest,
        jpeg=frame.b64(),
        width=frame.width,
        height=frame.height,
        mode=s.mode,
        target_app=s.target_app,
        platform=resolve_platform(s.platform),
    )


def _line(line, frame) -> bool:
    """Accept one direct gesture. No planner lines, held input, hidden line breaks or trailing prose."""
    if not isinstance(line, str) or not line.isprintable() or len(line) > 4096:
        return False
    cmd = parse_line(line, width=frame.width, height=frame.height)
    if not isinstance(cmd, Command):
        return False
    if cmd.verb == "type":
        return cmd.args["text"].isprintable() and line == "type " + quote(cmd.args["text"])
    if cmd.verb == "press":
        return line in NAVIGATION_KEYS
    if cmd.verb == "click":
        return line in (format_command(cmd), format_command(cmd).removesuffix(" left"))
    if cmd.verb == "scroll" and max(abs(cmd.args["dx"]), abs(cmd.args["dy"])) > 99999:
        return False
    return cmd.verb in ("move", "double", "drag", "scroll") and line == format_command(cmd)


def _receipt(status, visual="unavailable", observation=None):
    return dict(status=status, visual=visual, observation=observation)


@dataclass
class Step:
    before: Observation
    connected: Callable[[], bool]
    sent_seq: int | None = None
    sent_ts: float | None = None

    def claim(self, s) -> bool:
        """After the gate's last await and immediately before computer.commands."""
        frame = s.ring.newest()
        if (
            self.sent_seq is not None
            or not self.connected()
            or self.before.serial + 1 != s.serial
            or not self.before.matches(s, frame)
        ):
            return False
        self.sent_seq = frame.seq
        self.sent_ts = frame.meta["client_ts"]
        s.step_used_seq = frame.seq
        if self.before.mode != "dry-run":
            # A disconnect or timeout can leave input in flight. No sequence
            # number or elapsed delay alone establishes when it finished.
            s.step_pending_cmd = s.cmd_id
        return True

    def note_result(self, s, reply):
        """Preserve the completion boundary independently of visual proof or success."""
        if self.before.mode == "dry-run" or not isinstance(reply, dict):
            return
        at, finished = reply.get("at"), reply.get("_step_finished")
        if not all(type(t) in (float, int) and math.isfinite(t) for t in (at, finished)):
            return
        if self.sent_ts <= at <= finished:
            s.step_after = finished
            s.step_pending_cmd = None

    def interrupted(self):
        return _receipt("uncertain" if self.sent_seq is not None else "refused")

    async def run(self, s, line):
        frame = s.ring.newest()
        if not self.connected() or not self.before.matches(s, frame):
            return _receipt("stale")
        brain = s.brain(decider="local", model=NoModel())
        brain.telemetry = None
        brain.executor.step = self
        await brain.raw([line], frame=frame)
        if self.sent_seq is None:
            return _receipt("refused" if self.before.matches(s, s.ring.newest()) else "stale")
        if not brain.acted:
            return _receipt("uncertain")
        _, ack = brain.acted[-1]
        if ack.error or ack.unconfirmed or ack.unverified:
            return _receipt("uncertain")
        if self.before.mode == "dry-run":
            return _receipt("dry-run")
        if s.step_pending_cmd is not None:
            return _receipt("acknowledged")
        await s.ring.wait_for(
            lambda f: f.seq > self.sent_seq and f.meta.get("captured", -1) > s.step_after,
            min(s.cfg.app_response_timeout_s, 3.0),
        )
        latest = s.ring.newest()
        if (
            not self.connected()
            or not _eligible(s)
            or not _usable(s, latest)
            or s.step_observation is not self.before
            or self.before.generation != s._frame_generation
            or self.before.mode != s.mode
            or self.before.target != s.target_app
            or latest.seq <= self.sent_seq
        ):
            return _receipt("acknowledged")
        observation = _observe(s, latest)
        visual = "unchanged" if self.before.sha256 == observation["sha256"] else "changed"
        return _receipt("acknowledged", visual, observation)


async def control(s, req, reader, sole_client):
    """Called only after the hub's local token and single-client checks."""
    s.idle()
    if not _eligible(s):
        raise ValueError("step requires a local owner app, private capture, confirmations and the local safety gate")
    if req["op"] == "observe_step":
        peek = req.get("peek", False)
        if set(req) - {"op", "peek"} or type(peek) is not bool:
            raise ValueError("observe_step accepts only an optional boolean peek")
        if s.step_pending_cmd is not None:
            raise ValueError("input completion time unavailable, reconnect the app")
        if s.status == "Paused" or s.frames_held is not None:
            raise ValueError("private screen frame unavailable")
        # A supervisor can check the heartbeat without superseding the last
        # frame shown to the person. A spent frame can never be re-issued.
        if not await s.ring.wait_for(
            lambda f: (
                peek or f.seq > s.step_used_seq and (s.step_after is None or f.meta.get("captured", -1) > s.step_after)
            ),
            0.15 if peek or not s.ring.newest() else 2,
        ):
            raise ValueError("no fresh screen frame")
        frame = s.ring.newest()
        await s.wait_for_frame_meta(frame)
        s.idle()
        if (
            not sole_client()
            or not _eligible(s)
            or not _usable(s, frame)
            or frame is not s.ring.newest()
            or (not peek and frame.seq <= s.step_used_seq)
        ):
            raise ValueError("private screen frame unavailable")
        return _observe(s, frame, peek=peek)

    before = s.step_observation
    if (
        set(req) != {"op", "session", "seq", "sha256", "line"}
        or before is None
        or req["session"] != s.id
        or type(req["seq"]) is not int
        or req["seq"] != before.seq
        or before.seq <= s.step_used_seq
        or req["sha256"] != before.sha256
        or before.serial != s.serial
        or not before.matches(s, s.ring.newest())
    ):
        return _receipt("stale")
    if not _line(req["line"], s.ring.newest()):
        return _receipt("refused")

    # Mark the sequence spent before yielding. Keep watching the mapping
    # through approval. A lost receipt can never turn a replay into more input.
    s.step_used_seq = s.ring.seq
    disconnect = asyncio.create_task(reader.read(1))
    step = Step(before, lambda: sole_client() and not reader.at_eof() and not disconnect.done())
    s.job = job = asyncio.create_task(step.run(s, req["line"]))
    try:
        await asyncio.wait((job, disconnect), return_when=asyncio.FIRST_COMPLETED)
        if disconnect.done() and not job.done():
            job.cancel()
        return await job
    except asyncio.CancelledError:
        if asyncio.current_task().cancelling():
            raise
        return step.interrupted()
    finally:
        disconnect.cancel()
        if not job.done():
            job.cancel()
        await asyncio.gather(disconnect, job, return_exceptions=True)
        if s.step_observation is before:
            s.step_observation = None
        if s.job is job and not s.stopping and not s.closing and s.fresh_after is None:
            await s.label("Listening")
