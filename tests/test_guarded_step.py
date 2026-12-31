"""Real local control and WebSocket traffic. All pictures and input are synthetic."""

import asyncio
import base64
import hashlib
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from websockets.asyncio.client import connect

import freefall.server as server
from freefall.config import Config
from freefall.server.session import HEADER
from brain_host import as_brain_host
from test_control_token import ask, file_token
from test_server import frame, send, until
from ws_test_server import APP_OWNER_TOKEN, owner_fields, socket_dir


def test_step_version_is_an_offline_probe(capsys):
    from freefall.cli import build_parser
    from freefall.server.step import STEP_VERSION

    with pytest.raises(SystemExit) as done:
        build_parser().parse_args(["--step-version"])
    assert done.value.code == 0
    assert STEP_VERSION == 1
    assert capsys.readouterr().out == "1\n"


@asynccontextmanager
async def brain(monkeypatch, *, owner=True, **settings):
    """A real server on a loopback port selected by the OS, with a temporary control socket."""
    as_brain_host(monkeypatch, "macos")
    listen = server.listen
    listeners = []

    @asynccontextmanager
    async def recording_listen(*a, **kw):
        async with listen(*a, **kw) as listener:
            listeners.append(listener)
            yield listener

    monkeypatch.setattr(server, "listen", recording_listen)
    monkeypatch.setenv(server.OWNER_TOKEN_ENV, APP_OWNER_TOKEN if owner else "")
    monkeypatch.setattr(server.session_mod, "get_provider", lambda *_: pytest.fail("requested a model"))
    cfg = Config(provider="fake:demo", stt="off", decider="local", app_response_timeout_s=0.12, **settings)
    assert not cfg.drive_allowed
    with socket_dir() as tmp:
        path = Path(tmp) / ("control.json" if sys.platform == "win32" else "control.sock")
        monkeypatch.setattr(server, "socket_path", lambda _: path)
        ready = asyncio.Event()
        service = asyncio.create_task(server.serve("127.0.0.1", 0, cfg, on_listening=ready.set))
        try:
            async with asyncio.timeout(5):
                await ready.wait()
            port = listeners[0].sockets[0].getsockname()[1]

            async def control(op, **args):
                return await ask(path, dict(token=file_token(path), op=op, **args))

            yield f"ws://127.0.0.1:{port}/v1/session", path, control
        finally:
            service.cancel()
            await asyncio.gather(service, return_exceptions=True)


@asynccontextmanager
async def client(url, mode="drive", *, owner=True, **options):
    async with connect(url, proxy=None) as ws:
        proof = owner_fields() if owner else {}
        data = dict(
            mode=mode,
            modes=["dry-run", "background", "drive", "guide"],
            drive_consent=mode == "drive",
            target_app="FixtureApp",
            capture="app",
            confirmations=True,
            platform="macos",
        )
        await send(ws, "session.create", **{**data, **options, **proof})
        created = await until(ws, "session.created")
        if owner:
            assert created["owner_proof"] == server.owner_proof(
                APP_OWNER_TOKEN, server.OWNER_BRAIN_ROLE, proof["owner_nonce"]
            )
        await until(ws, "computer.label.updated", label="Listening")
        yield ws, created["session"]


async def picture(ws, seq=1, color="white", captured=1.0, *, sent=None, **changes):
    jpeg = frame(seq, color)[HEADER.size :]
    await ws.send(HEADER.pack(1, sent if sent is not None else max(captured or 1, 1), seq) + jpeg)
    data = dict(seq=seq, display=2, scale=2, width=128, height=96, region=[20, 20, 64, 48], windows=1)
    if captured is not None:
        data["captured"] = captured
    await send(ws, "media.frame.meta", **{**data, **changes})
    return jpeg


def expectation(observed, line="move 12 14"):
    return dict(session=observed["session"], seq=observed["seq"], sha256=observed["sha256"], line=line)


async def result(ws, cmd, *, ok=True, at=2.0, finished=None, **fields):
    reply = dict(cmd_id=cmd["cmd_id"], ok=ok, at=at, **fields)
    await ws.send(
        json.dumps(
            dict(
                type="computer.command.results", ts=finished if finished is not None else at, data={"results": [reply]}
            )
        )
    )


def no_visual(status):
    return {"value": dict(status=status, observation=None, visual="unavailable")}


async def needs_reconnect(control):
    for peek in (True, False):
        answer = await control("observe_step", peek=peek)
        assert answer == {"error": "input completion time unavailable, reconnect the app"}


@pytest.mark.parametrize("mode", ["dry-run", "background", "drive"])
def test_one_step_returns_only_fresh_pixels_and_never_replays(monkeypatch, mode):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url, mode) as (ws, session):
            assert await ask(path, {"op": "observe_step"}) == {"error": "unauthorized"}
            jpeg = await picture(ws)
            before = (await control("observe_step"))["value"]
            assert before == dict(
                session=session,
                seq=1,
                sha256=hashlib.sha256(jpeg).hexdigest(),
                jpeg=base64.b64encode(jpeg).decode(),
                width=128,
                height=96,
                target_app="FixtureApp",
                mode=mode,
                platform="macos",
            )
            step = expectation(before)
            pending = asyncio.create_task(control("step", **step))
            (command,) = (await until(ws, "computer.commands"))["cmds"]
            assert (command["line"], command["mode"]) == (step["line"], mode)
            assert "busy" in (await control("step", **step))["error"]
            # A picture taken before the action, delivered after the reply, cannot be proof.
            await result(ws, command)
            await picture(ws, 2, "red", captured=1.9)
            changed = await picture(ws, 3, "blue", captured=2.2)
            if mode == "dry-run":
                assert await pending == no_visual("dry-run")
            else:
                after = await pending
                assert after == {
                    "value": dict(
                        status="acknowledged",
                        visual="changed",
                        observation={
                            **before,
                            "seq": 3,
                            "jpeg": base64.b64encode(changed).decode(),
                            "sha256": hashlib.sha256(changed).hexdigest(),
                        },
                    )
                }
            assert await control("step", **step) == no_visual("stale")
            assert await control("tasks") == {"value": []}

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        "pixels",
        "mapping",
        "restored",
        "held",
        "modifier",
        "second-client",
        "declined",
        "multi-window",
        "window-restored",
        "old-pixels",
    ],
)
def test_recheck_at_dispatch_after_approval(monkeypatch, change):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            pending = asyncio.create_task(control("step", **expectation(before, "click 15 25")))
            prompt = await until(ws, "confirm.request")
            assert "click 15 25" in prompt["summary"]
            if change == "pixels":
                await picture(ws, 2, "red")
            elif change == "mapping":
                await picture(ws, 2, region=[21, 20, 64, 48])
            elif change == "restored":
                await picture(ws, 2, "red")
                await picture(ws, 3)
            elif change == "held":
                await send(ws, "client.state", frames_held="hidden")
                await send(ws, "client.state")
                await picture(ws, 2)
            elif change == "modifier":
                await send(ws, "client.state", held=["cmd"])
            elif change == "old-pixels":
                await picture(ws, 2, captured=1.1, sent=5)
            elif change in {"multi-window", "window-restored"}:
                await picture(ws, 2, windows=2)
                if change == "window-restored":
                    await picture(ws, 3)
            elif change == "second-client":
                async with client(url):
                    assert "only one app" in (await control("observe_step"))["error"]
                    await send(ws, "confirm.reply", confirm_id=prompt["confirm_id"], approved=True)
                    assert await pending == no_visual("refused")
                    await until(ws, "computer.label.updated", label="Listening")
                    return
            await send(ws, "confirm.reply", confirm_id=prompt["confirm_id"], approved=change != "declined")
            assert await pending == no_visual("refused" if change == "declined" else "stale")
            await until(ws, "computer.label.updated", label="Listening")  # fails on any command

    asyncio.run(run())


@pytest.mark.parametrize(
    "outcome",
    [
        "unchanged",
        "no-frame",
        "late",
        "no-time",
        "unconfirmed",
        "rejected",
        "multi-window",
        "stalled",
        "invalid-ack-time",
    ],
)
def test_acknowledgement_alone_never_proves_a_change(monkeypatch, outcome):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            step = expectation(before, "click 15 25")
            pending = asyncio.create_task(control("step", **step))
            prompt = await until(ws, "confirm.request")
            await picture(ws, 2, captured=1.5)  # identical heartbeat during approval
            await send(ws, "confirm.reply", confirm_id=prompt["confirm_id"], approved=True)
            (command,) = (await until(ws, "computer.commands"))["cmds"]
            assert command["line"] == "click 15 25" and "confirmed" not in command
            if outcome == "unchanged":
                await picture(ws, 3, captured=2.1)  # the pixels beat the ack
                await result(ws, command)
                assert await pending == {
                    "value": dict(status="acknowledged", visual="unchanged", observation={**before, "seq": 3})
                }
            else:
                if outcome == "rejected":
                    await result(ws, command, ok=False, error="secure_field")
                elif outcome == "unconfirmed":
                    await result(ws, command, observed={"confirm": "unconfirmed"})
                else:
                    await result(ws, command, at=1.1 if outcome == "invalid-ack-time" else 2.0)
                    if outcome == "late":
                        await picture(ws, 3, "red", captured=1.9)
                    if outcome == "no-time":
                        await picture(ws, 3, "red", captured=None)
                    if outcome in {"multi-window", "stalled", "invalid-ack-time"}:
                        await picture(
                            ws,
                            3,
                            "red",
                            captured=2.1,
                            sent=6 if outcome == "stalled" else 2.2,
                            windows=2 if outcome == "multi-window" else 1,
                        )
                expected = "uncertain" if outcome in {"unconfirmed", "rejected"} else "acknowledged"
                assert await pending == no_visual(expected)
                if outcome in {"late", "no-time", "multi-window", "stalled"}:
                    # A new sequence on an old image is still no basis for another action.
                    assert "error" in await control("observe_step", peek=True)
                    await picture(ws, 4, "blue", captured=7)
                    assert (await control("observe_step"))["value"]["seq"] == 4
            await until(ws, "computer.label.updated", label="Listening")
            assert await control("step", **step) == no_visual("stale")

    asyncio.run(run())


@pytest.mark.parametrize("scope", ["escape", "user-input"])
@pytest.mark.parametrize("sent", [True, False])
def test_takeover_stops_pending_or_sent_input(monkeypatch, scope, sent):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            step = expectation(before, "move 10 15" if sent else "click 15 25")
            pending = asyncio.create_task(control("step", **step))
            event = await until(ws, "computer.commands" if sent else "confirm.request")
            await send(ws, "computer.input.nack", scope=scope, cmd_ids=[])
            assert await pending == no_visual("uncertain" if sent else "refused")
            await until(ws, "computer.label.updated", label="Paused")
            if not sent:
                await send(ws, "confirm.reply", confirm_id=event["confirm_id"], approved=True)
            await picture(ws, 2)
            assert await control("step", **step) == no_visual("stale")

    asyncio.run(run())


def test_closed_control_cancels_pending_approval(monkeypatch):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            if sys.platform == "win32":
                _, writer = await asyncio.open_connection("127.0.0.1", json.loads(path.read_text())["port"])
            else:
                _, writer = await asyncio.open_unix_connection(str(path))
            step = expectation(before, "click 15 25")
            writer.write(json.dumps(dict(op="step", token=file_token(path), **step)).encode() + b"\n")
            await writer.drain()
            prompt = await until(ws, "confirm.request")
            writer.close()
            await writer.wait_closed()
            await until(ws, "computer.label.updated", label="Listening")
            await send(ws, "confirm.reply", confirm_id=prompt["confirm_id"], approved=True)
            await picture(ws, 2)
            assert await control("step", **step) == no_visual("stale")
            await send(ws, "invalid")
            await until(ws, "error")  # no command after the late reply either

    asyncio.run(run())


def test_bad_requests_are_refused_without_echo_or_fallback(monkeypatch):
    async def run():
        async with brain(monkeypatch) as (url, path, control):
            assert await control("observe_step") == {"offline": True}
            async with client(url) as (ws, _):
                await picture(ws)
                before = (await control("observe_step"))["value"]
                step = expectation(before)
                for mismatch in (dict(session="s_old"), dict(seq=True), dict(seq=2), dict(sha256="0" * 64)):
                    assert await control("step", **{**step, **mismatch}) == no_visual("stale")
                for line in (
                    "click -1 10",
                    "click 128 0",
                    "move 2 4\npress x",
                    "press x+y",
                    "move 2 4 extra",
                    "hold cmd",
                    "release all",
                    'type "first\\nsecond"',
                    "copy 1 2 12 12",
                    'open "FixtureApp"',
                    "task done 1",
                    "wait 50",
                    None,
                    ["move 2 4"],
                ):
                    assert await control("step", **expectation(before, line)) == no_visual("refused")
                assert await control("step", **step, mode="drive") == no_visual("stale")
                assert await ask(path, dict(op="step", **step)) == {"error": "unauthorized"}
                await send(ws, "client.state", frames_held="private detail")
                await send(ws, "invalid")
                await until(ws, "error")
                assert await control("step", **step) == no_visual("stale")
                assert "error" in await control("observe_step")

    asyncio.run(run())


@pytest.mark.parametrize(
    "owner,settings",
    [
        (False, {}),
        (True, {"capture": "screen"}),
        (True, {"target_app": None}),
        (True, {"confirmations": False}),
        (True, {"mode": "guide"}),
    ],
)
def test_requires_a_verified_single_private_app(monkeypatch, owner, settings):
    async def run():
        async with brain(monkeypatch, owner=owner) as (url, path, control):
            async with client(url, owner=owner, **{"mode": "dry-run", **settings}) as (ws, _):
                await picture(ws)
                assert "error" in await control("observe_step")
                assert "error" in await control("step", line="move 10 12")
                legacy = (await control("observe"))["value"]
                assert legacy["seq"] == 1 and legacy["tasks"] == []

    asyncio.run(run())


def test_heartbeat_peek_does_not_replace_an_observed_frame(monkeypatch):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            assert await control("observe_step") == {"error": "no fresh screen frame"}
            await picture(ws)
            initial = (await control("observe_step", peek=True))["value"]
            assert await control("step", **expectation(initial)) == no_visual("stale")
            before = (await control("observe_step"))["value"]
            await picture(ws, 2, captured=1.5)
            await send(ws, "invalid")
            await until(ws, "error")  # the WebSocket heartbeat has been received before the socket peek
            heartbeat = (await control("observe_step", peek=True))["value"]
            assert heartbeat == {**before, "seq": 2}
            assert "error" in await control("observe_step", peek="true")
            assert await control("step", **expectation(heartbeat)) == no_visual("stale")
            pending = asyncio.create_task(control("step", **expectation(before)))
            (command,) = (await until(ws, "computer.commands"))["cmds"]
            await result(ws, command)
            await picture(ws, 3, "red", captured=3)
            receipt = (await pending)["value"]
            assert receipt["visual"] == "changed"
            # The post-action image can serve as the basis for one explicitly requested next action.
            following = asyncio.create_task(control("step", **expectation(receipt["observation"], "move 22 24")))
            (second,) = (await until(ws, "computer.commands"))["cmds"]
            assert second["line"] == "move 22 24" and second["frame_seq"] == 3
            await result(ws, second, at=3.2)
            await picture(ws, 4, "red", captured=3.5)
            assert (await following)["value"]["visual"] == "unchanged"
            await send(ws, "computer.input.nack", scope="escape", cmd_ids=[])
            await until(ws, "computer.label.updated", label="Paused")
            await picture(ws, 5, "red", captured=4)
            assert "error" in await control("observe_step", peek=True)

    asyncio.run(run())


def test_split_metadata_and_private_capture_are_required(monkeypatch):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await ws.send(frame(1, "white"))
            assert await control("observe_step") == {"error": "private screen frame unavailable"}
            for seq, changes in enumerate(
                (
                    {"captured": None},
                    {"captured": 1, "sent": 5},
                    {"captured": 6, "sent": 5},
                    {"windows": 0},
                    {"windows": 2},
                    {"windows": True},
                    {"scale": None},
                ),
                2,
            ):
                await picture(ws, seq, **changes)
                await send(ws, "invalid")
                await until(ws, "error")
                assert await control("observe_step") == {"error": "private screen frame unavailable"}

    asyncio.run(run())


async def one_gesture(ws):
    async with asyncio.timeout(3):
        while True:
            message = json.loads(await ws.recv())
            if message["type"] == "confirm.request":
                await send(ws, "confirm.reply", confirm_id=message["data"]["confirm_id"], approved=True)
            if message["type"] == "computer.commands":
                (command,) = message["data"]["cmds"]
                assert "confirmed" not in command
                return command


@pytest.mark.parametrize("timing", ["finished", "during-drag", "missing", "inverted"])
def test_feedback_requires_a_capture_after_the_last_event(monkeypatch, timing):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            pending = asyncio.create_task(control("step", **expectation(before, "drag 11 12 25 29")))
            command = await one_gesture(ws)
            await picture(ws, 2, "red", captured=2.1)
            if timing == "missing":
                await send(ws, "computer.command.results", results=[dict(cmd_id=command["cmd_id"], ok=True, at=2)])
            else:
                await result(ws, command, at=2, finished=1.9 if timing == "inverted" else 2.2)
            if timing == "finished":
                await picture(ws, 3, "blue", captured=2.3)
                assert (await pending)["value"]["observation"]["seq"] == 3
            else:
                assert await pending == no_visual("acknowledged")
                if timing in {"missing", "inverted"}:
                    # Neither the in-flight JPEG nor an arbitrary later one proves completion.
                    await needs_reconnect(control)
                    await picture(ws, 3, "blue", captured=3)
                    await send(ws, "invalid")
                    await until(ws, "error")
                    await needs_reconnect(control)

    asyncio.run(run())


@pytest.mark.parametrize("change", [{"windows": 2}, {"region": [21, 20, 64, 48]}])
def test_losing_the_window_binding_preserves_the_input_cutoff(monkeypatch, change):
    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            pending = asyncio.create_task(control("step", **expectation(before)))
            command = await one_gesture(ws)
            await picture(ws, 2, captured=1.4, **change)
            await picture(ws, 3, "red", captured=1.5)
            await result(ws, command, at=2, finished=2.2)
            assert await pending == no_visual("acknowledged")
            assert "error" in await control("observe_step", peek=True)
            # A fresh capture after the completed gesture can be used again.
            await picture(ws, 4, "blue", captured=2.3)
            fresh = (await control("observe_step"))["value"]
            assert fresh["seq"] == 4
            assert await control("step", **expectation(before)) == no_visual("stale")
            next_step = asyncio.create_task(control("step", **expectation(fresh, "move 21 22")))
            second = await one_gesture(ws)
            assert second["line"] == "move 21 22" and second["frame_seq"] == 4
            await result(ws, second, at=3)
            await picture(ws, 5, "blue", captured=3.1)
            assert (await next_step)["value"]["visual"] == "unchanged"

    asyncio.run(run())


@pytest.mark.parametrize(
    "line",
    [
        "click 11 12",
        "click 11 12 right",
        "double 11 12",
        "drag 11 12 25 29",
        "move 11 12",
        "scroll 64 48 0 -120",
        "press tab",
        'type "the synthetic note"',
    ],
)
def test_one_command_per_gesture_no_raw_log(monkeypatch, tmp_path, capsys, line):
    async def run():
        async with brain(monkeypatch, log_sessions=True, runs_dir=str(tmp_path)) as (url, path, control):
            async with client(url) as (ws, _):
                await picture(ws)
                before = (await control("observe_step"))["value"]
                pending = asyncio.create_task(control("step", **expectation(before, line)))
                command = await one_gesture(ws)
                assert command["line"] == line
                await result(ws, command)
                await picture(ws, 2, "red", captured=3.0)
                answer = await pending
                assert answer["value"]["status"] == "acknowledged"
                assert answer["value"]["visual"] == "changed"
                assert line not in str(answer)
                await until(ws, "computer.label.updated", label="Listening")
        assert line not in str(capsys.readouterr())
        assert all(line not in path.read_text() for path in tmp_path.rglob("*.jsonl"))

    asyncio.run(run())


@pytest.mark.parametrize("refused", [False, True])
def test_unverified_type_and_secure_refusal_never_retry(monkeypatch, refused):
    create = server.Session.create
    sessions = []

    async def remember(self, *args):
        await create(self, *args)
        self.typed_line.text = "previous"
        sessions.append(self)

    monkeypatch.setattr(server.Session, "create", remember)

    async def run():
        async with brain(monkeypatch) as (url, path, control), client(url) as (ws, _):
            await picture(ws)
            before = (await control("observe_step"))["value"]
            pending = asyncio.create_task(control("step", **expectation(before, 'type "synthetic"')))
            command = await one_gesture(ws)
            if refused:
                await result(ws, command, ok=False, error="secure_field")
            else:
                await result(ws, command, observed={"verified": False})
            assert await pending == no_visual("uncertain")
            if refused:
                assert sessions[0].typed_line.text == "previous"
            await until(ws, "computer.label.updated", label="Listening")

    asyncio.run(run())


def test_no_ack_is_uncertain_and_consumes_the_frame(monkeypatch):
    request = server.Session.request

    async def short_request(self, key, kind, timeout, **payload):
        return await request(self, key, kind, 0.03 if kind == "computer.commands" else timeout, **payload)

    monkeypatch.setattr(server.Session, "request", short_request)

    async def run():
        async with brain(monkeypatch) as (url, path, control):
            async with client(url) as (ws, _):
                await picture(ws)
                step = expectation((await control("observe_step"))["value"])
                pending = asyncio.create_task(control("step", **step))
                await until(ws, "computer.commands")
                assert await pending == no_visual("uncertain")
                await until(ws, "computer.label.updated", label="Listening")
                assert await control("step", **step) == no_visual("stale")
                await picture(ws, 2, captured=3.0)
                await needs_reconnect(control)
            async with client(url) as (ws, session):
                await picture(ws)
                assert (await control("observe_step"))["value"]["session"] == session != step["session"]
                assert await control("step", **step) == no_visual("stale")

    asyncio.run(run())
