"""Private, per-lease RustDesk gesture guard. Never opens a display or sends input.

The trusted driver owns both approvals, its pipe and the remote connection.
It supplies fresh session pixels and checks them again at dispatch. A ready
response is permission for one attempt, never evidence the input ran.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import re
import sys
from dataclasses import dataclass
from time import monotonic

from PIL import Image

from .commands import Command
from .decide.local import risky
from .gesture import MAX_AGE_S, parse_gesture
from .platforms import PLATFORMS
from .redact import redact, scrub_long_tokens
from .safety import SafetyGate, Verdict
from .safety.gate import UNKNOWN_FOCUS
from .typed_text import kind_of
from .types import Frame

MAX_JPEG = 1280 * 1024
MAX_BASE64 = 4 * ((MAX_JPEG + 2) // 3)
MAX_REVIEW_S = 20


@dataclass
class Review:
    frame: Frame
    digest: str
    pending: str | None = None


def _frame(packet: dict, last_seq: int) -> Frame:
    if packet.keys() != {"op", "seq", "width", "height", "jpeg", "peek"} or type(packet["peek"]) is not bool:
        raise ValueError
    seq, w, h, data = packet["seq"], packet["width"], packet["height"], packet["jpeg"]
    if type(seq) is not int or not last_seq < seq < 2**53:
        raise ValueError
    if (
        not all(type(n) is int and 1 <= n <= 2000 for n in (w, h))
        or not isinstance(data, str)
        or len(data) > MAX_BASE64
    ):
        raise ValueError
    frame = Frame(base64.b64decode(data, validate=True), w, h, monotonic(), seq)
    if len(frame.jpeg) > MAX_JPEG or not frame.jpeg.endswith(b"\xff\xd9") or frame.b64() != data:
        raise ValueError
    with Image.open(io.BytesIO(frame.jpeg), formats=["JPEG"]) as image:
        if image.size != (w, h) or image.format != "JPEG":
            raise ValueError
        image.load()
    return frame


def _supported(cmd: Command, frame: Frame) -> bool:
    """Only the subset the attended driver can deliver as one complete gesture."""
    a = cmd.args
    if cmd.verb == "click":
        return a["button"] in ("left", "right") and a["count"] == 1
    if cmd.verb == "drag":
        return (a["x1"], a["y1"]) != (a["x2"], a["y2"])
    if cmd.verb == "scroll":
        return (
            (a["x"], a["y"]) == (frame.width // 2, frame.height // 2)
            and a["dx"] == 0
            and 0 < abs(a["dy"]) <= 1200
            and a["dy"] % 120 == 0
        )
    if cmd.verb == "type":
        return 0 < len(a["text"]) <= 500
    if cmd.verb == "press":
        return a["keys"] not in (["space"], ["forwarddelete"])
    return cmd.verb in ("move", "double")


def _sensitive(text: str) -> bool:
    return (
        risky(text)
        or kind_of(text) != "text"
        or scrub_long_tokens(redact(text)) != text
        or re.fullmatch(r"\d[\d -]{3,15}", text.strip()) is not None
    )


class Session:
    def __init__(self, start: dict):
        if (
            start.keys() != {"op", "mode", "session", "platform"}
            or start["op"] != "start"
            or start["mode"] not in ("observe", "control")
            or start["platform"] not in PLATFORMS
            or not re.fullmatch("[a-f0-9]{32}", start["session"])
        ):
            raise ValueError
        self.session = start["session"]
        self.mode = "drive" if start["mode"] == "control" else "dry-run"
        self.gate = SafetyGate(platform=start["platform"], live=True)
        self.gate.untasked = True
        self.review: Review | None = None
        self.last_seq = 0
        self.last_at = 0.0

    def fresh(self, review: Review) -> bool:
        now = monotonic()
        return now - self.last_at <= MAX_AGE_S and now - review.frame.t < MAX_REVIEW_S

    def frame(self, packet: dict) -> dict:
        frame = _frame(packet, self.last_seq)
        digest = hashlib.sha256(frame.jpeg).hexdigest()
        if not packet["peek"]:
            self.review = Review(frame, digest)
        elif self.review and (digest != self.review.digest or not self.fresh(self.review)):
            # Even a change back or a resumed stream needs a new observation.
            self.review = None
        self.last_seq, self.last_at = frame.seq, frame.t
        return dict(
            seq=frame.seq,
            width=frame.width,
            height=frame.height,
            jpeg=packet["jpeg"],
            sha256=digest,
            mode=self.mode,
            reviewValid=self.mode == "drive" and self.review is not None,
        )

    def pulse(self, packet: dict) -> dict:
        """The trusted receiver rechecked identical pixels. Never arm or renew a review here."""
        seq = packet["seq"]
        if (
            packet.keys() != {"op", "seq", "frameSeq", "sha256"}
            or packet["op"] != "pulse"
            or type(seq) is not int
            or not self.last_seq < seq < 2**53
        ):
            raise ValueError
        self.last_seq = seq
        review = self.review
        if (
            self.mode != "drive"
            or not review
            or type(packet["frameSeq"]) is not int
            or packet["frameSeq"] != review.frame.seq
            or packet["sha256"] != review.digest
            or not self.fresh(review)
        ):
            self.review = None
            return {"seq": seq, "reviewValid": False}
        self.last_at = monotonic()
        return {"seq": seq, "reviewValid": True}

    async def step(self, packet: dict) -> dict:
        # Spend before awaiting the gate. Only a matching human review can resume.
        review, self.review = self.review, None
        if self.mode != "drive":
            return {"status": "refused"}
        if (
            not review
            or not self.fresh(review)
            or type(packet.get("seq")) is not int
            or packet["seq"] != review.frame.seq
            or packet.get("sha256") != review.digest
        ):
            return {"status": "stale"}
        fields = {"op", "seq", "sha256", "line"}
        if review.pending:
            fields.add("approved")
        if packet.keys() != fields:
            return {"status": "refused"}
        line = packet["line"]
        cmd = parse_gesture(line, review.frame)
        if not cmd or not _supported(cmd, review.frame):
            return {"status": "refused"}
        binding = f"{self.session}\n{review.frame.seq}\n{review.digest}\n{line}"
        digest = hashlib.sha256(binding.encode()).hexdigest()
        if review.pending and not (packet["approved"] == review.pending == digest):
            return {"status": "refused"}

        source_seq = self.last_seq
        verdict = await self.gate.assess(cmd, review.frame)
        if cmd.verb == "type":
            text = cmd.args["text"]
            combined = self.gate.typed_line + text
            # A literal space can activate a button. Keep that focus check,
            # and refuse any other risk before offering a human review.
            if verdict.action != "allow" and not (verdict.action == "confirm" and verdict.reason == UNKNOWN_FOCUS):
                return {"status": "refused"}
            if _sensitive(text) or _sensitive(combined) or self.gate.text_rules(combined):
                return {"status": "refused"}
            # Remote video cannot establish that the focused field is safe.
            verdict = Verdict("confirm", "verify the editable field and literal text", force=True)

        async def confirm(candidate, _verdict):
            return candidate is cmd

        if review.pending:
            self.gate.confirm = confirm
        try:
            verdict = await self.gate.finalize(cmd, verdict)
        finally:
            self.gate.confirm = None
        if self.last_seq != source_seq or not self.fresh(review):
            return {"status": "stale"}
        if verdict.declined and review.pending is None:
            review.pending = digest
            self.review = review
            return {"status": "confirmation_required", "digest": digest}
        if verdict.action != "allow":
            return {"status": "refused"}
        return {"status": "ready", "verb": cmd.verb, "args": cmd.args}


def _unique(fields):
    packet = dict(fields)
    if len(packet) != len(fields):
        raise ValueError
    return packet


async def serve() -> None:
    session = None
    while raw := sys.stdin.buffer.readline(MAX_BASE64 + 8192):
        if not raw.endswith(b"\n"):
            raise ValueError
        packet = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        if session is None:
            session = Session(packet)
            answer = {"state": "ready"}
        elif packet["op"] == "frame":
            answer = session.frame(packet)
        elif packet["op"] == "pulse":
            answer = session.pulse(packet)
        elif packet["op"] == "step":
            answer = await session.step(packet)
        else:
            raise ValueError
        print(json.dumps(answer, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except BrokenPipeError:
        sys.exit(1)
    except Exception:
        # A broken protocol closes this lease. Never echo packets or pixels in diagnostics.
        print('{"status":"refused"}', flush=True)
        sys.exit(1)
