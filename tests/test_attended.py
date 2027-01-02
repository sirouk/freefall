"""Synthetic session frames only. No desktop, network, model, credentials or remote inputs."""

import asyncio
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PIL import Image

from freefall import attended
from freefall.attended import Session
from brain_host import as_brain_host

START = dict(op="start", session="a" * 32, platform="linux", mode="control")
STALE = {"status": "stale"}
REFUSED = {"status": "refused"}


@pytest.fixture(autouse=True)
def linux_host(monkeypatch):
    as_brain_host(monkeypatch, "linux")


def frame(seq=1, color="white", peek=False):
    buf = io.BytesIO()
    Image.new("RGB", (128, 96), color).save(buf, "JPEG")
    return dict(op="frame", seq=seq, width=128, height=96, jpeg=base64.b64encode(buf.getvalue()).decode(), peek=peek)


def step(picture, line="move 10 12"):
    return dict(op="step", seq=picture["seq"], sha256=picture["sha256"], line=line)


def digest(req, session=START["session"]):
    value = "\n".join([session, str(req["seq"]), req["sha256"], req["line"]])
    return hashlib.sha256(value.encode()).hexdigest()


def send(session, req):
    return asyncio.run(session.step(req))


def pipe(*packets):
    # Only the source tree and Pillow are visible to the isolated python.
    path = os.pathsep.join(str(Path(p).resolve().parents[1]) for p in (attended.__file__, Image.__file__))
    result = subprocess.run(
        [sys.executable, "-B", "-P", "-S", "-m", "freefall.attended"],
        env={"PYTHONPATH": path},
        input=b"".join(
            (json.dumps(packet).encode() if isinstance(packet, dict) else packet) + b"\n" for packet in packets
        ),
        capture_output=True,
        timeout=10,
    )
    assert result.stderr == b""
    return result.returncode, [json.loads(line) for line in result.stdout.splitlines()]


@pytest.mark.parametrize("platform", ["linux", "macos", "windows"])
def test_real_pipe_requires_review_then_yields_one_attempt_and_new_pixels(platform):
    picture, next_picture = frame(), frame(3, "blue")
    sha = hashlib.sha256(base64.b64decode(picture["jpeg"])).hexdigest()
    req = dict(op="step", seq=1, sha256=sha, line="click 10 12")
    approved = dict(req, approved=digest(req))
    code, output = pipe(
        dict(START, platform=platform), picture, req, frame(2, peek=True), approved, approved, next_picture
    )
    assert code == 0
    assert output[0] == {"state": "ready"}
    assert output[1] == dict(
        seq=1, sha256=sha, jpeg=picture["jpeg"], width=128, height=96, mode="drive", reviewValid=True
    )
    assert output[2] == {"status": "confirmation_required", "digest": digest(req)}
    assert output[3] == dict(output[1], seq=2)
    assert output[4] == {"status": "ready", "verb": "click", "args": dict(x=10, y=12, button="left", count=1)}
    assert output[5] == STALE
    assert output[6]["jpeg"] == next_picture["jpeg"] and output[6]["sha256"] != sha


@pytest.mark.parametrize(
    "line, verb, args, needs_review",
    [
        ("move 0 95", "move", dict(x=0, y=95), False),
        ("scroll 64 48 0 -1200", "scroll", dict(x=64, y=48, dx=0, dy=-1200), False),
        ("press tab", "press", dict(keys=["tab"]), False),
        ("click 127 95 right", "click", dict(x=127, y=95, button="right", count=1), True),
        ("double 20 60", "double", dict(x=20, y=60), True),
        ("drag 3 4 5 6", "drag", dict(x1=3, y1=4, x2=5, y2=6), True),
        ("press return", "press", dict(keys=["return"]), True),
        ("press delete", "press", dict(keys=["delete"]), True),
        (r'type "café \"one\" \\ two"', "type", dict(text='café "one" \\ two'), True),
    ],
)
def test_structured_action(line, verb, args, needs_review):
    session = Session(START)
    req = step(session.frame(frame()), line)
    if needs_review:
        assert send(session, req) == {"status": "confirmation_required", "digest": digest(req)}
        req["approved"] = digest(req)
    assert send(session, req) == dict(status="ready", verb=verb, args=args)
    assert send(session, req) == STALE


def test_observe_mode_and_peeks_never_arm_a_command():
    session = Session(dict(START, mode="observe"))
    pic = session.frame(frame())
    assert pic["mode"] == "dry-run"
    assert not pic["reviewValid"]
    assert send(session, step(pic)) == REFUSED
    session = Session(START)
    peek = session.frame(frame(peek=True))
    assert not peek["reviewValid"]
    assert send(session, step(peek)) == STALE


@pytest.mark.parametrize("change", ["forged", "line", "session", "digest", "seq", "bool", "changed", "new", "extra"])
def test_approval_is_exact_and_cannot_be_replayed(change):
    session = Session(START)
    req = step(session.frame(frame()), "double 1 2")
    approval = dict(req, approved=digest(req))
    if change != "forged":
        assert send(session, req)["status"] == "confirmation_required"
    wrong = approval.copy()
    if change == "line":
        wrong["line"] = "double 2 1"
    if change == "session":
        wrong["approved"] = digest(req, "b" * 32)
    if change == "digest":
        wrong["sha256"] = "0" * 64
    if change == "seq":
        wrong["seq"] = 2
    if change == "bool":
        wrong["seq"] = True
    if change == "changed":
        session.frame(frame(2, "blue", peek=True))
        session.frame(frame(3, peek=True))
    if change == "new":
        session.frame(frame(2))
    if change == "extra":
        wrong["unchecked"] = True
    assert send(session, wrong) in (REFUSED, STALE)
    assert send(session, approval) == STALE


@pytest.mark.parametrize("gap", [True, False])
def test_unchanged_heartbeat_never_revives_expired_review(monkeypatch, gap):
    now = 1
    monkeypatch.setattr(attended, "monotonic", lambda: now)
    session = Session(START)
    req = step(session.frame(frame()), "click 10 20")
    assert send(session, req)["status"] == "confirmation_required"
    if gap:
        now += 4
        assert not session.frame(frame(2, peek=True))["reviewValid"]
    else:
        for seq in range(2, 22):
            now += 1
            assert session.frame(frame(seq, peek=True))["reviewValid"] == (seq < 21)
    assert not session.frame(frame(22, peek=True))["reviewValid"]
    assert send(session, dict(req, approved=digest(req))) == STALE
    assert session.frame(frame(23))["reviewValid"]


def test_pulse_rechecks_only_an_existing_frame_without_a_second_decode(monkeypatch):
    session = Session(START)
    req = step(session.frame(frame()), "click 10 20")
    assert send(session, req)["status"] == "confirmation_required"
    monkeypatch.setattr(attended, "_frame", lambda *_: pytest.fail("decoded another frame"))
    probe = dict(op="pulse", seq=2, frameSeq=req["seq"], sha256=req["sha256"])
    assert session.pulse(probe) == {"seq": 2, "reviewValid": True}
    assert send(session, dict(req, approved=digest(req)))["status"] == "ready"
    assert not session.pulse(dict(probe, seq=3))["reviewValid"]


@pytest.mark.parametrize("changed", [{"frameSeq": 2}, {"sha256": "b" * 64}, {"frameSeq": True}])
def test_pulse_cannot_change_the_frame_or_revive_a_review(changed):
    session = Session(START)
    req = step(session.frame(frame()))
    probe = dict(op="pulse", seq=2, frameSeq=req["seq"], sha256=req["sha256"])
    assert not session.pulse({**probe, **changed})["reviewValid"]
    assert not session.pulse(dict(probe, seq=3))["reviewValid"]
    assert send(session, req) == STALE
    with pytest.raises(ValueError):
        session.pulse(dict(probe, seq=3))


@pytest.mark.parametrize("gap", [True, False])
def test_pulse_cannot_extend_a_deadline(monkeypatch, gap):
    now = 10
    monkeypatch.setattr(attended, "monotonic", lambda: now)
    session = Session(START)
    req = step(session.frame(frame()))
    probe = dict(op="pulse", seq=2, frameSeq=req["seq"], sha256=req["sha256"])
    for seq in range(2, 22):
        now += 4 if gap else 1
        assert session.pulse(dict(probe, seq=seq))["reviewValid"] == (not gap and seq < 21)
    assert send(session, req) == STALE


def test_split_sensitive_text_is_refused_across_reviewed_steps():
    session = Session(START)
    first = step(session.frame(frame()), 'type "pass"')
    assert send(session, first)["status"] == "confirmation_required"
    assert session.gate.typed_line == ""
    assert send(session, dict(first, approved=digest(first)))["status"] == "ready"
    assert session.gate.typed_line == "pass"
    assert session.gate.confirm is None
    assert send(session, step(session.frame(frame(2)), 'type "word"')) == REFUSED
    assert session.gate.typed_line == "pass"


def test_gate_is_rechecked_after_approval_and_change_during_assessment_is_stale(monkeypatch):
    session = Session(START)
    req = step(session.frame(frame()), "click 3 1")
    assert send(session, req)["status"] == "confirmation_required"
    assess = session.gate.assess

    async def changed(*args):
        verdict = await assess(*args)
        session.frame(frame(2, "red", peek=True))
        return verdict

    monkeypatch.setattr(session.gate, "assess", changed)
    assert send(session, dict(req, approved=digest(req))) == STALE
    assert send(session, req) == STALE


@pytest.mark.parametrize(
    "line",
    [
        "move 128 95",
        "move 1 1\nclick 1 1",
        "click 1 2 middle",
        "click 1 2 left x2",
        "move 1 1 # extra",
        "drag 3 4 3 4",
        "scroll 1 1 0 120",
        "scroll 64 48 0 1320",
        "press cmd+v",
        "press space",
        "hold mouse",
        "copy 0 0 96 96",
        'open "Demo"',
        'type "password"',
        'type "442211"',
        'type "line\\nnext"',
        'type "' + "x" * 501 + '"',
    ],
)
def test_unsupported_or_sensitive_never_offer_approval(line):
    session = Session(START)
    picture = session.frame(frame())
    assert send(session, step(picture, line)) == REFUSED
    assert send(session, step(picture)) == STALE


@pytest.mark.parametrize(
    "invalid",
    [
        START,
        dict(frame(2), width=129),
        dict(frame(2), height=True),
        dict(frame(2), peek="false"),
        dict(frame(2), jpeg=base64.b64encode(b"\xff\xd8notjpeg\xff\xd9").decode()),
        dict(frame(2), jpeg="$badbase64"),
        frame(1),
        frame(2**53),
        b"not json",
        b'{"op":"step","op":"frame"}',
        b"x" * (attended.MAX_BASE64 + 8192),
    ],
)
def test_protocol_corruption_closes_the_lease_without_echo(invalid):
    code, output = pipe(START, frame(), invalid, frame(3))
    assert code != 0
    assert len(output) == 3
    assert output[-1] == REFUSED


@pytest.mark.parametrize("bad", [dict(mode="other"), dict(platform="other"), dict(session="aaa"), dict(unsafe=True)])
def test_start_is_bound_once_to_known_settings(bad):
    with pytest.raises(ValueError):
        Session(dict(START, **bad))
