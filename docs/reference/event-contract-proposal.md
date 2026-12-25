# Shot event contract for reliable integration (proposal)

25 December 2026 · Claude · For Codex's review · **Proposal only. Nothing here is implemented.**

Fork only. Not for upstream submission.

## Why

A consumer of the WebSocket today cannot tell two deliveries of one shot from two shots, cannot
tell a late update from a stale one, cannot learn that an accepted trigger produced nothing, and
cannot tell a simulated shot from a real one. The AYRLOFT application already needs all four. Its
simulator invented a `capture_failed` event and a `revision` field that this server does not send.

This proposal adds them without changing anything an existing consumer reads.

## What exists today (fork `main`, `da47378`)

| Behaviour | Where |
| --- | --- |
| `shot` is emitted as soon as OPS metrics exist, with `pending: {"iwr6843": true, "camera": true}` when slow hardware is still working | `_emit_initial_ops_shot` |
| `shot_update` follows with the finished shot. It carries **no `pending` key at all**, so nothing on the wire says it is the last | `_finalize_shot_detected` |
| With no slow hardware, one `shot` is the whole story | `on_shot_detected` |
| If the enrichment queue is full or a 20 second deadline passes, a `shot_update` carries `pending: {}` and `enrichment: {"status": "skipped", "reason": ...}`. **A second `shot_update` for the same shot follows** when it is finalized on OPS data, with a speed corrected by the table angle and no marker tying it to the first. A late hardware result is discarded | `_emit_ops_enrichment_skipped`, `_SHOT_ENRICHMENT_DEADLINE_S` |
| `session_state` sends every stored shot on connect and on request | `_session_state_payload` |
| `session_cleared` and `shot_deleted` remove rows. A shot is addressed by its timestamp | `apply_clear_session`, `apply_delete_shot` |
| `trigger_diagnostic` and `trigger_status` describe trigger handling for the debug screen | `_emit_iwr6843_trigger_status` and others |
| A `session_uuid` is created once per logging session, and (in fork PR #2) a per-session `trigger_id` is written to the session log. **Neither is on the WebSocket** | `session_logger.py`; `launch_monitor.py`: "not part of the websocket payload" |
| A server restart loses in-flight shots silently | no handling |
| Mock shots carry `mode: "mock"` inside the shot, which `shot_to_dict` then removes from the event | `shot_to_dict` |
| An accepted trigger whose buffer yields no shot produces no public event | observed with the scenario player |

The statements about `pending`, the two updates for a skipped shot and the silent trigger were
observed by running the real pipeline with the scenario player (`claude/scenario-player`,
fixtures `injected_two_channels`, `injected_enrichment_queue_full` and `raw_ops_noise_only`).

## Principles

1. **Additive only.** Existing event names, keys and values are untouched. Everything new lives in
   one new key, `capture`, or in one new event. A consumer that ignores unknown keys and unknown
   events behaves exactly as before.
2. **Identity comes from the server, never from the consumer.**
3. **The server reports what it knows happened, and nothing it merely supposes.** See "What can
   never be reported".
4. **Synthetic is a property of the capture, set at the source, and can never be changed later.**

## 1. Identity

| Field | Meaning | Lifetime |
| --- | --- | --- |
| `boot_id` | A UUID created when the server process starts | One process |
| `session_uuid` | A UUID for one recording session. New on every server start, and new whenever the operator starts a new session | One session |
| `trigger_id` | An integer, starting at 1 in each session and increasing by one for every **accepted** trigger. Never reused. Gaps do not occur; an accepted trigger that fails keeps its number | One session |
| `capture_id` | `"<session_uuid>:<trigger_id>"`. The identity of one accepted trigger and everything that follows from it | Permanent |
| `revision` | An integer per `capture_id`, starting at 1 and strictly increasing with each distinct state the server publishes for that capture | Per capture |
| `sequence` | An integer per `boot_id`, increasing by one for every capture event the server emits. For detecting gaps on one connection only | One process |

Clearing a profile's rows (`clear_session` today) is **not** a new session: identities are kept and
the rows are reported removed. Only an explicit new session, or a restart, changes `session_uuid`.

A shot's timestamp stays what it is today. It is no longer the identity.

## 2. The `capture` block

Added as a new top-level key beside `shot`, `stats` and `pending` on `shot` and `shot_update`, and
on each entry of `session_state.shots`:

```json
"capture": {
  "schema": 1,
  "boot_id": "5d0c7e1a-9a41-4d5e-8b1b-6b1f0f6f3a10",
  "session_uuid": "0b6f2a4e-3c1d-4f7a-9e55-0c1d2e3f4a5b",
  "trigger_id": 17,
  "capture_id": "0b6f2a4e-3c1d-4f7a-9e55-0c1d2e3f4a5b:17",
  "revision": 2,
  "phase": "final",
  "sequence": 1042,
  "emitted_at": "2026-12-25T15:04:05.123Z",
  "origin": "physical",
  "synthetic": null,
  "raw_buffer": "stored",
  "supersedes_revision": 1
}
```

| Key | Values |
| --- | --- |
| `phase` | `provisional`: OPS metrics only, slower hardware still working. `final`: the server will send nothing more for this capture unless it must correct it. `corrected`: a revision published **after** a `final`. `failed`: see section 4 |
| `origin` | `physical` or `synthetic` |
| `synthetic` | `null` for physical. Otherwise `{"level": 1 | 2 | 3, "scenario": "<name>", "player_version": "<version>"}`, where the level says how much real processing ran (see the scenario player's documentation) |
| `raw_buffer` | `stored`: the OPS rolling buffer for this trigger is on disk. `not_stored`: it was captured and processed but not kept. `missing`: the radar returned no buffer. `invalid`: a buffer arrived and could not be parsed |
| `supersedes_revision` | The revision this one replaces, or `null` for revision 1 |

`phase` is the single source of truth for finality. Today nothing is: a final event has no
`pending` key, a provisional one has a non-empty one, and a skipped shot's two updates cannot be
told apart. `pending` and `enrichment` are left exactly as they are.

## 3. Provisional, final and corrected

| Sequence of events for one capture | Meaning |
| --- | --- |
| `shot` r1 `provisional` → `shot_update` r2 `final` | The normal two-step result |
| `shot` r1 `final` | No slow hardware configured |
| `shot` r1 `provisional` → `shot_update` r2 `provisional` with `enrichment.status: "skipped"` → `shot_update` r3 `final` | Hardware was skipped or timed out. Both updates are sent as today; the revisions and `phase` now order them and mark the last |
| … `final` → `shot_update` r3 `corrected` | Reserved. The server does not do this today: a late result is discarded. If a later change lets a late result replace a deadline-limited final, it must arrive as `corrected` with a higher revision |
| `shot` r1 `provisional`, then nothing | The server stopped. See section 6 |

Rules for the server:

- A revision's content never changes. A different state needs a new revision.
- After `final`, the only permitted next phase is `corrected`. After `failed`, nothing.
- A `corrected` revision may withdraw a value the `final` carried. A consumer must be ready to stop
  displaying a number it had shown.

## 4. Accepted triggers that fail

A new event, `capture_failed`, for a trigger the server **accepted** and that produced no shot:

```json
{
  "capture": { "...": "as above", "revision": 1, "phase": "failed", "raw_buffer": "missing" },
  "failure": {
    "stage": "buffer_read",
    "reason": "buffer_not_returned",
    "detail": "no reply to buffer request within 1.5 s",
    "shot_result": "none"
  }
}
```

| `stage` | `reason` (examples) | `raw_buffer` | What happened |
| --- | --- | --- | --- |
| `buffer_read` | `buffer_not_returned`, `buffer_truncated` | `missing` or `invalid` | The trigger fired and the radar did not hand over a usable buffer |
| `buffer_parse` | `buffer_unparseable` | `invalid` | A buffer arrived and could not be decoded |
| `detection` | `no_ball_in_buffer`, `speed_out_of_range` | `stored` or `not_stored` | The buffer is good and holds no shot |
| `processing` | `processing_error` | `stored` or `not_stored` | The server raised while turning a good buffer into a shot |

This separates the two things the brief asks to keep apart:

- **Missing raw buffer:** `raw_buffer` is `missing` or `invalid`. There is nothing to reprocess.
- **Missing shot result:** `raw_buffer` is `stored` and `shot_result` is `none`. The evidence
  exists and can be replayed offline.

`capture_failed` is always revision 1 and always terminal. It never carries a `shot`.

Failure of the **slower hardware only** is not a `capture_failed`. The shot exists; its angle is
absent. That stays in `shot.launch_angle_vertical_quality` (fork PR #3) on a normal `final`.

### What can never be reported

**A swing that nothing detected produces no event of any kind.** The server cannot know it
happened. Nothing in this contract may be read as "the player swung and we missed it".

Equally, `capture_failed` does **not** say a swing occurred. It says a trigger was accepted. With a
sound trigger, a dropped club, a shout or a neighbouring bay can fire it. The wording a consumer
shows should be about the trigger ("heard something, saw no ball"), not about the player.

Only an independent sensor that establishes a swing took place (for example the camera seeing the
club pass) could justify a "missed swing" report. That would be a separate, later proposal with its
own event, and its own evidence field.

## 5. Duplicate delivery, reconnect and replay

**The consumer's rule, in full:**

| Incoming | Consumer already holds for that `capture_id` | Action |
| --- | --- | --- |
| Any event | Nothing | Store it |
| Revision higher than held | A lower revision, not terminal | Replace |
| Revision equal to held | Same revision | Ignore. If the content differs, keep the first, and record a contract violation |
| Revision lower than held | A higher revision | Ignore |
| `corrected`, revision higher | `final` | Replace, and withdraw anything the new state no longer supports |
| Anything | `failed` | Ignore, and record a contract violation |
| `provisional` or `final` | `final` at a lower revision, incoming phase not `corrected` | Ignore, and record a contract violation |
| Event with `origin` different from what is held for that capture | Any | Ignore, and record a contract violation |
| Event with no `capture` block | n/a | Legacy server. Treat as today; identity is unknown and nothing can be deduplicated |

Delivery is at-least-once. Order is not guaranteed across a reconnect. Following the table makes
both harmless.

**Reconnect.** `session_state` gains, additively:

```json
"capture_state": {
  "schema": 1,
  "boot_id": "…", "session_uuid": "…", "origin": "physical",
  "last_sequence": 1042, "last_trigger_id": 17,
  "captures": [
    { "capture_id": "…:16", "revision": 2, "phase": "final" },
    { "capture_id": "…:17", "revision": 1, "phase": "failed" }
  ]
}
```

and each entry of `shots` carries its own `capture` block. A consumer reconciles by `capture_id` and
revision with the table above. `captures` includes failed triggers, which `shots` cannot.

**Gap detection.** On one connection, a jump in `sequence` means events were missed; the consumer
requests `get_session`. `sequence` is meaningless across a change of `boot_id`.

**Replay.** A replayed event is byte-identical to the original, including `emitted_at`. A consumer
therefore cannot and need not tell a replay from a first delivery.

## 6. Server restarts and session resets

| Event | `boot_id` | `session_uuid` | `trigger_id` | Consumer action |
| --- | --- | --- | --- | --- |
| Reconnect, same process | Same | Same | Continues | Reconcile from `session_state` |
| Server restart | **New** | **New** | Restarts at 1 | Close the old session. Any capture left `provisional` is marked **interrupted** locally. It is never completed, never guessed, and never shown as a result |
| Operator starts a new session | Same | **New** | Restarts at 1 | As above for the old session's `provisional` captures |
| Operator clears a profile's rows | Same | Same | Continues | Remove the rows named by `session_cleared`. Identities stay retired |
| Operator deletes one shot | Same | Same | Continues | Remove that capture. Its `capture_id` is retired and never reused |

"Interrupted" is a consumer-side state, because a server that has stopped cannot announce it. The
server's part is to make it detectable: a new `boot_id` and `session_uuid` on the first event after
restart.

Proposed for `shot_deleted` and `session_cleared`: add `capture_id` (or a list of them) beside the
existing timestamp and profile fields.

## 7. Synthetic and physical captures

- `origin` is set where the capture enters the server and copied to every revision.
- A session is wholly one origin. `capture_state.origin` states it. The server refuses to start a
  scenario player in a session that has physical captures, and the reverse.
- A synthetic capture never becomes physical, whatever is done to it afterwards, including being
  stored, exported, re-imported or replayed.
- A consumer must refuse to mix origins in one session, and must never use a synthetic capture in
  an accuracy record or a calibration. AYRLOFT already refuses this for reference sessions.
- Today's mock monitor will set `origin: "synthetic"` with `level: 2`. Its `mode: "mock"` stays
  where it is.

## 8. Compatibility

| Existing consumer | Effect |
| --- | --- |
| Kiosk UI (`ui/`) | None. It reads `shot`, `stats`, `pending`, `enrichment`. It will not subscribe to `capture_failed` |
| Phone transports (BLE, network stream) | None. Their `event_id` and catch-up rules are separate and unchanged. A later step could carry `capture_id` there too |
| Session log | Already holds `session_uuid` and, with PR #2, `trigger_id`. This proposal puts the same identity on the wire, so a log line and an event can be matched |
| Simulator connectors | None |
| AYRLOFT application | Replaces its invented `revision` and `capture_failed` with these |

Nothing is removed, renamed or retyped. A test will assert that every key present on `shot` and
`shot_update` before the change is present and equal after it, for every scenario fixture.

## 9. Decisions for Codex

1. `capture` as one nested block, as proposed, or the same fields flat at the top level?
2. `capture_id` as `"<session_uuid>:<trigger_id>"`, or an opaque UUID per capture with both parts
   beside it?
3. Is `capture_failed` the right single event, or would you rather failures arrive as `shot_update`
   with no `shot`? I prefer a separate event: an old consumer then cannot mistake it for a shot.
4. Should a failed trigger that is plainly noise (`no_ball_in_buffer`) be sent at all, or only
   counted in `capture_state`? Sending it is honest; it may also be frequent with a sound trigger.
5. Does AYRLOFT need `sequence`, given that reconciliation by revision already makes gaps harmless?
6. The wording rule in "What can never be reported": agreed?

## 10. What implementing it would touch

For scoping only; not started.

- `session_logger.py` / `launch_monitor.py`: expose `session_uuid`; create `boot_id`; keep a
  per-capture revision counter.
- `server.py`: build the `capture` block in the three places events are emitted; emit
  `capture_failed` where a trigger is already logged as failed; extend `session_state`.
- Depends on fork PR #2 (`trigger_id`) and PR #3 (quality evidence).
- Tests: every row of the tables in sections 3 to 6, plus the compatibility assertion in section 8.
