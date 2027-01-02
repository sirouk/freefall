# Freefall protocol

`freefall-protocol.v1.json` is the client-brain wire contract as JSON Schema
(draft 2020-12). One WebSocket per session at `ws://127.0.0.1:8765/v1/session`.
Each text frame is one JSON envelope `{type, id, session, ts, data}` and
validates against the schema; binary frames carry media with a 13-byte header
(`x-media`).

## What the file holds

- `$defs/Envelope`: the envelope, the list of event types, and which `data`
  schema each type uses. Brain frames always carry `id`, `session` and `ts`.
- One `$defs` entry per payload, with `x-events` (the event names that use it),
  `x-direction` (`client-to-brain` or `brain-to-client`), `x-swift` (the
  Swift type) and `examples`.
- `x-media`, `x-modes` (`dry-run` is the default), `x-capabilities`,
  `x-client-errors` and `x-observed-via`: the enumerations clients share.
- `x-draw`: drawing on screen (shapes, ink, the answer card): the lines, options,
  limits and user controls. The macOS client implements it; Windows and Linux
  are marked TODO there and do not send the `draw` capability yet.

Unknown fields are rejected (`additionalProperties: false`), so a field added
on one side and not here fails the tests.

## Who checks it

| Implementation | Test |
|---|---|
| Python brain | `tests/test_protocol_spec.py`: the events the brain receives and emits match the spec, emitted keyword fields are known, every frame of a fake dry-run session validates, the media header and modes match |
| Swift client | `tests/test_protocol_spec.py` reads `Protocol.swift` (events, fields, JSON types, what may be null); `ProtocolSpecTests.swift` decodes every example into the Swift types |
| Rust clients | `clients/core/tests/spec.rs`: events, media header, modes, client payload keys, brain examples parse |
| Rust brain | `clients/protocol/tests/spec.rs`: every client example decodes for each of its events, every payload accepts all of its schema's properties and rejects unknown ones |

`make test-protocol` runs all four.

## Changing the protocol

1. Edit the schema first, with an example for any new payload.
2. Update the brain, the Swift client and `clients/protocol/src/` (`lib.rs`
   for the clients, `brain.rs` for what the brain receives).
3. `make test-protocol`. A new optional field keeps v1; removing or renaming a
   field, or changing what a field means, needs v2 at a new path.

## Rules every client keeps

- Dry-run is the default mode: plan every event, post nothing.
- Guide mode never acts: the client itself refuses every input-posting line
  (click, press, type, element lines) in a guide session, whatever the brain sends.
- `session.create.platform` (`macos`, `windows`, `linux`; absent: the brain
  assumes its own OS) tells the brain which keyboard to plan for: ctrl
  shortcuts on Windows and Linux, where `cmd` is the Windows or Super key.
- Full-screen capture is the default; Private mode binds to one app instance
  (pid plus start time) and fails closed (no window, no frame; a foreign frame
  or a reused pid stops capture for good).
- Accessibility reads only the bound target. Secure text fields and everything
  under them are never read or listed. Another app's name never goes to the
  brain (`client.state.frontmost_app` is the target's name or null).
- Esc twice stops everything (`computer.input.nack` with scope `escape`). A client
  that draws clears its drawings on one Esc and says so (`draw.event` cleared).
- `open_not_found` may carry one guess for a name close to an installed app's:
  `open_not_found: did_you_mean=<name>`. One line, at most 80 characters, no
  control characters or double quotes, never a path or link, and
  `open "<name>"` finds that app. The client never opens the guess itself. It
  sends none when two apps are as close, when a lookup step matched two apps,
  or when the session has a `target_app` (Private mode never names an app).
- Drawings never post input and are never drawn over a password field.
- A client without UI denies every `confirm.request`.
- The brain listens on loopback only unless the user opts into a remote brain.

## Saved routines

A client that owns local routines advertises `routines` in `session.create`.
Wait for `session.created.routines == true` before sending `routines.set`.
That message replaces the named plans in this session only. An empty list
clears them. Registration never starts a task or reads another client's files.

In Private mode, the last `task.updated` for a successful, user-started
planner task can include a `routine` candidate. Offer it for review before
saving. A done status alone is insufficient. Each step names a role and
label, or explicitly returns control to the planner. A search step references
a one-based word in the original request. No element numbers, coordinates,
field values or raw typing commands belong in a routine. A single left click
can become a press on the named element under it. For other gestures the
element, when known, is only a hint for the planner.

The user can type or say `run <name>` in the same target app. An explicit Run
button sets `input.text.append.routine_only` to reject a missing routine
instead of treating the stale name as a new request. A unique,
enabled target in the current table goes through normal safety checks,
confirmation and client acknowledgment. Each following step waits for a
screen captured after the previous action, even if the pixels look the same.
For clients without capture timestamps, a frame received after acknowledgment
can serve as the fresh observation. If no fresh screen arrives, replay stops. An
unresolved step on a fresh screen passes the original request and progress to
the configured planner. A denial, a stop or an uncertain acknowledgment ends
the run. Guide never acts. Clients without this capability keep the ordinary task flow.

## Guarded desktop steps

A local supervisor can request one gesture against the exact image it showed
to a person. The brain uses its existing direct-command parser, local safety
gate, confirmation UI and WebSocket events. This adds two operations to the
authenticated local control socket only. There is no planner, provider call,
automatic retry or fallback to whole-screen capture in this path.

### Start an attended session

Check that `freefall --step-version` and `freefall-client --step-version`
both print `1`. Package and WebSocket versions alone cannot identify support.
Start a dedicated brain and one macOS client with a fresh, isolated home and
the same `FREEFALL_OWNER_TOKEN` in their child environments. Generate 32 random
bytes as 64 lowercase hex characters for each launch. The client and brain
prove possession to each other. Keep the secret out of arguments and files.

For example, the supervisor can launch these processes after selecting
an unused loopback port and the target app's bundle identifier.

```sh
freefall serve --host 127.0.0.1 --port "$PORT" --provider fake:demo \
  --decider local --stt off --only-named-hosted
freefall-client connect --brain "ws://127.0.0.1:$PORT/v1/session" \
  --target-app "$APP" --capture app --mode dry-run --owner-bound \
  --overlay --confirmations on --interrupt-on-input yes --once 120
```

Guarded steps require exactly one target window in the private image. On
macOS this counts the bound process's on-screen layer-zero window rectangles
intersecting the capture. The count cannot identify a particular window,
tab or document. Check those identities independently. For real input the person
must explicitly consent to `--mode drive --drive-consent` instead of
`--mode dry-run`. Keep the overlay visible, confirmations on and interruption
on user input enabled. Esc twice stops the session's work. The macOS
`--owner-bound` client accepts only Dry-run and Drive. Ordinary Freefall
clients retain their existing modes.

### Socket exchange

On macOS connect to `~/.freefall/control-<port>.sock` under the isolated home.
Read the separate local control token from its sibling `.token` file for
the `token` field of every request. This token also authorizes ordinary brain
commands. Keep it, the owner token, JPEGs, and typed text private.
Send one newline-terminated JSON object per connection and keep both halves
open through the newline-terminated reply. Closing the connection cancels
pending approval. A disconnect after dispatch can leave the result unknown.

```json
{"op":"observe_step","token":"<control token>"}
{"op":"observe_step","peek":true,"token":"<control token>"}
{"op":"step","session":"<session>","seq":17,"sha256":"<digest>","line":"click 11 12","token":"<control token>"}
```

* `observe_step` returns `{"value": observation}`. An observation contains
  `session`, `seq`, `target_app`, `platform`, `mode`, pixel `width` and `height`,
  base64 `jpeg`, and the lowercase hex `sha256` of the JPEG bytes. Validate the
  session, app and mode before displaying it. Each observation supersedes the
  last one. A heartbeat with `peek: true` reads without changing that binding.
* `step` takes the observed session, sequence and digest, and one canonical
  Freefall line in image pixels. Supported gestures are `move`, `click`
  (including `click X Y right`), `double`, `drag`, `scroll`, printable
  `type "text"` and `press` with a single navigation key, Return, Tab, Escape,
  Delete or Space. The native client can refuse typing when it cannot
  verify an editable field. A step never grants permission to type into
  a password field.
* The brain consumes the observation before waiting for approval and
  rechecks it immediately before dispatch. A newer identical heartbeat is
  acceptable. Changed image bytes, a changed coordinate mapping, an old
  stream, a privacy hold, held keys or another command invalidate the step.
  Capture metadata must include a timestamp, a positive scale and exactly
  one target window. A step requires one idle, verified loopback owner app.
* A successful exchange returns `{"value":{"status":"acknowledged","visual":"changed","observation":…}}`.
  `acknowledged` records the client response. `changed` and `unchanged` compare
  JPEG bytes in a **newer** observation. The client must capture it strictly
  after finishing the entire gesture. On the client clock this requires
  `frame.captured > command.results envelope ts >= result.at`, since a drag
  may start at `at` and finish later. This image can anchor the next gesture. The
  comparison alone cannot establish which action caused a change or whether
  the intended task succeeded. Without such an image, `visual` is
  `unavailable` and `observation` is `null`.
* A window change during input can invalidate the picture. If the client
  confirmed when input ended, `observe_step` can resume with a single-window
  capture taken after that time. A missing result or inconsistent timestamps
  leave completion unknown. Both ordinary and heartbeat observations then
  return `input completion time unavailable, reconnect the app`. Reconnect the
  private client and review a new image before considering any further input.
* Other statuses are `dry-run` (simulated), `stale` or `refused` (no dispatch),
  and `uncertain` (an input may have occurred). Re-observe before deciding
  what to do. Never replay an input automatically after a timeout, error,
  lost receipt or missing visual evidence.
* Before an app connects the brain answers `{"offline":true}`. A busy session,
  missing frame, incomplete metadata or failed authorization returns
  `{"error":"…"}`. Startup may wait for a fresh frame within its deadline.
  Stop on loss of the attended session or a privacy hold.

## Attended RustDesk guard

A trusted Linux supervisor starts one `python3 -B -P -m freefall.attended`
process per requested lease. Use Python 3.11 or later with the fork's `src`
directory on `PYTHONPATH` and the Pillow pin from `pyproject.toml`. This private
stdio helper uses the same gesture grammar and offline safety gate as guarded
steps. It has no listener, display access, planner or input driver.

After the operator selects the target and mode, the supervisor may start
the empty guard while waiting for RustDesk. Never send it a picture or a
gesture until the remote person accepts and the supervisor verifies the
session. Close the guard on a failed connection. Exchange one UTF-8 JSON
object per line, in order. Keep the pipes, pictures, approvals and text private.

1. Send `start` once with `op`, `session` (fresh 32 lowercase hex characters),
   `platform` (remote `windows`, `macos` or `linux`) and `mode` (`observe` or
   `control`). Wait for `{"state":"ready"}`.
2. Send `op: "frame"` with a strictly increasing positive `seq`, pixel
   `width` and `height` up to 2000, a base64 `jpeg` up to 1280 KiB decoded
   and `peek: false`. The reply includes the picture, its lowercase SHA-256
   digest and mode (`dry-run` or `drive`). A full heartbeat uses `peek: true`
   and preserves a review only for an identical encoding. For a control
   review, a trusted supervisor that has independently checked continuous
   video, unchanged raw pixels and current permissions may instead send
   `op: "pulse"` with a new increasing `seq`, the original `frameSeq` and its
   `sha256`. The reply echoes the new sequence and `reviewValid`. Never use a
   timer or the agent's claim as evidence that the picture is unchanged.
   A changed frame, a gap over three seconds or a review age of 20 seconds
   requires a fresh observation. The boolean `reviewValid` signals whether
   the guard still holds the control observation. Clear outstanding proposals
   when false, even on a byte-identical heartbeat. A true value never grants
   permission to send input or extends the original deadline.
3. For control, send `op: "step"` with the reviewed `seq`, `sha256` and one
   canonical `line`. Supported inputs include move, left or right click,
   double click, drag, centered vertical scrolling in steps of 120 up to
   1200, navigation keys, Tab, Escape, Return, Backspace (`press delete`)
   and printable text up to 500 characters. Keep credentials out of this
   channel. A video-only view cannot identify secure fields reliably.
4. On `confirmation_required`, show the operator the exact proposal and
   picture privately. For typing, verify a normal editable field. Only after
   an independent approval, repeat that step once with `approved` equal to
   the returned `digest`. It is the SHA-256 hex of the session, decimal
   sequence, picture hash and line joined by LF in UTF-8. It identifies the
   proposal. The supervisor must authenticate the operator separately and
   never accept approval from the agent. On refusal, discard the proposal.
5. Only `status: "ready"` provides a `verb` and `args` for one attempt.
   Recheck the lease, session, geometry and exact current image at dispatch.
   Collect a separate native result and a frame sampled after the gesture
   finishes. Never retry automatically. On `stale` or `refused`, no input
   is permitted. Close the helper on disconnect, protocol failure, stop,
   privacy hold or an uncertain outcome.
