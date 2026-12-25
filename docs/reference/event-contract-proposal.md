# Shot event contract for reliable integration (proposal)

25 December 2026 · Claude · Revision 2, after Codex's review of `71277d1` · **Proposal only. Nothing here is implemented.**

Fork only. Not for upstream submission.

## What changed in revision 2

| Review finding | Change |
| --- | --- |
| Trigger numbering conflicted with fork PR #2, which numbers rejected triggers too | `trigger_id` is PR #2's number. Gaps on the wire are normal and mean nothing. Identity no longer depends on the disk (section 1) |
| One `raw_buffer` field mixed "was a buffer captured" with "was it saved" | Two fields: `acquisition` and `storage` (section 2) |
| "Queue full or deadline" described as one sequence | Three distinct sequences, each observed and pinned by a fixture (section 3) |
| Duplicate and conflict rules had no order of precedence | An ordered rule list (section 5) |
| The reconnect snapshot lost failure details and could let a deleted shot return | The snapshot carries full latest states, failures and deletion markers, at a stated watermark (section 5) |
| I claimed a trigger that yields no shot is silent | Wrong. The real capture loop emits `trigger_diagnostic`. Corrected throughout |

Codex's answers to the six decisions are recorded in section 9. All six are agreed.

## Why

A consumer of the WebSocket today cannot tell two deliveries of one shot from two shots, cannot
tell a late update from a stale one, cannot tell which update is the last, and cannot tell a
simulated shot from a real one. It learns of a trigger that produced no shot only through a
debug-screen event with no identity. The AYRLOFT application needs all of these. Its simulator
invented a `capture_failed` event and a `revision` field that this server does not send.

This proposal adds them without changing anything an existing consumer reads.

## Words used here

The existing code uses `accepted` to mean "this trigger produced a shot". A buffer with no ball in
it is reported as `accepted: false, reason: "processing_failed"`. To avoid confusion this document
does not use "accepted" for triggers at all.

| Term | Meaning |
| --- | --- |
| **Reported trigger** | Any reply the trigger layer reports, usable or not. Each gets a `trigger_id` |
| **Rejected trigger** | A reported trigger the trigger layer discarded before any buffer reached processing |
| **Capture** | A reported trigger whose buffer was handed to processing. Only a capture can become a shot or a `capture_failed` |

## What exists today

Fork `main` at `da47378` unless marked. "Observed" means produced by the unmodified pipeline in the
scenario player (`claude/scenario-player`, `520ce86`), with the fixture named.

| Behaviour | Evidence |
| --- | --- |
| `shot` is emitted as soon as speed-radar metrics exist, with `pending: {"iwr6843": true}` when slow hardware is still working | Observed, `raw_normal_iron` |
| A final `shot_update` carries `shot` and `stats` and **no `pending` key**. Nothing on the wire marks it as the last | Observed, `injected_two_channels` |
| With no slow hardware, one `shot` is the whole story | `on_shot_detected` |
| **Enrichment queue full:** an immediate `shot_update` with `pending: {}` and `enrichment: {"status": "skipped", "reason": "queue_full"}`, then a second, final `shot_update` with an estimated angle and no quality block | Observed, `injected_enrichment_queue_full` |
| **Deadline missed (20 s):** one final `shot_update`, no `enrichment` key, no quality block. The late result is discarded | Observed, `injected_enrichment_deadline` |
| **Coordinator over capacity:** same code path as the deadline, reason logged as "coordinator capacity" | Read in `server.py`; not yet exercised |
| **Angle-radar worker raises:** a normal final `shot_update` whose quality block says `processing_failed` | Observed, `injected_processing_failed` |
| A capture that yields no shot emits `shot_processing` (`calculating`, `failed`) and `trigger_diagnostic` with `accepted: false, reason: "processing_failed"` | Observed through the real capture loop, `raw_ops_noise_only` |
| `session_state` sends every stored shot on connect and on request | `_session_state_payload` |
| Deleting a shot sends a fresh `session_state` to web clients. `shot_deleted` goes to the phone transports only. Clearing sends `session_cleared` | `apply_delete_shot`, `apply_clear_session` |
| A shot is addressed by its timestamp | `apply_delete_shot` |
| `session_uuid` and, in fork PR #2, `trigger_id` are written to the session log only. `next_trigger_id` returns nothing when logging is off | `session_logger.py` at `3abfb8c` |
| A server restart loses in-flight shots silently | no handling |
| Mock shots carry `mode: "mock"`, which `shot_to_dict` removes from the event | `shot_to_dict` |

## Principles

1. **Additive only.** Existing event names, keys and values are untouched. Everything new lives in
   one new key, `capture`, or in one new event. A consumer that ignores unknown keys and unknown
   events behaves exactly as before.
2. **Identity comes from the server, never from the consumer, and never from the disk.**
3. **The server reports what it knows happened, and nothing it merely supposes.** See "What can
   never be reported".
4. **Synthetic is a property of the capture, set at the source, and can never be changed later.**
5. **The promise is convergence on the latest state, not delivery of every event.** See section 5.

## 1. Identity

| Field | Meaning | Lifetime |
| --- | --- | --- |
| `boot_id` | A UUID created when the server process starts | One process |
| `session_uuid` | A UUID for one recording session. New on every server start and whenever the operator starts a new session | One session |
| `trigger_id` | The number fork PR #2 gives every **reported** trigger: 1, 2, 3… per session, rejected triggers included. Never reused | One session |
| `capture_id` | `"<session_uuid>:<trigger_id>"`. The identity of one capture and everything that follows from it | Permanent |
| `revision` | An integer per `capture_id`, starting at 1 and rising by one with each distinct state the server publishes for it | Per capture |
| `sequence` | An integer per `boot_id`, rising by one for every event on the ordered broadcast feed that carries a `capture` block or removes one | One process |

- **Gaps in `trigger_id` are normal.** Rejected triggers take numbers and produce no capture event,
  so a consumer may see 1 then 3. A gap is never evidence of a lost capture. Loss is detected with
  `sequence` and the snapshot, nothing else.
- **Identity must not depend on logging.** Today the session logger owns both `session_uuid` and
  the trigger counter and hands out nothing when it is disabled or has no file. Implementation
  moves both into a small identity service that the logger and the event code share, so a session
  with logging off or a full disk still numbers its triggers. This changes PR #2's
  `next_trigger_id`; the log format does not change.
- Clearing a profile's rows is not a new session. Identities are kept and the rows are reported
  removed. Only an explicit new session, or a restart, changes `session_uuid`.
- A shot's timestamp stays what it is. It is no longer the identity.

## 2. The `capture` block

A new top-level key beside `shot`, `stats` and `pending` on `shot` and `shot_update`, and on each
entry of `session_state.shots`:

```json
"capture": {
  "schema": 1,
  "boot_id": "5d0c7e1a-9a41-4d5e-8b1b-6b1f0f6f3a10",
  "session_uuid": "0b6f2a4e-3c1d-4f7a-9e55-0c1d2e3f4a5b",
  "trigger_id": 17,
  "capture_id": "0b6f2a4e-3c1d-4f7a-9e55-0c1d2e3f4a5b:17",
  "revision": 2,
  "phase": "final",
  "completion": "complete",
  "sequence": 1042,
  "emitted_at": "2026-12-25T15:04:05.123Z",
  "origin": "physical",
  "synthetic": null,
  "acquisition": "valid",
  "storage": "stored",
  "supersedes_revision": 1
}
```

| Key | Values |
| --- | --- |
| `phase` | `provisional`: more is expected. `final`: the server will send nothing more for this capture unless it must correct it. `corrected`: a revision published after a `final`. `failed`: see section 4 |
| `completion` | On `final` and `corrected` only. `complete`: every configured source reported, whatever it reported. `enrichment_queue_full`, `enrichment_deadline`, `enrichment_capacity`: the shot was finished on speed-radar data because slow hardware was skipped. A source that reported a failure is `complete`; its failure is in the shot's quality block |
| `origin` | `physical` or `synthetic` |
| `synthetic` | `null` for physical. Otherwise `{"level": 1 | 2 | 3, "scenario": "<name>", "player_version": "<version>"}` |
| `acquisition` | Whether a speed-radar buffer was obtained. `valid`, `missing` (the radar returned none) or `invalid` (one arrived and could not be parsed) |
| `storage` | Whether that buffer is on disk. `stored`, `disabled` (logging off), `failed` (a write was refused), `uncertain` (a write or flush ended in a state the server cannot confirm), `pending` (not yet attempted), `not_applicable` (nothing was acquired) |
| `supersedes_revision` | The revision this one replaces, or `null` for revision 1 |

`acquisition` and `storage` are independent. A good shot can have `storage: "failed"`. A capture
with no ball in it can be `valid` and `stored`. `storage` may change between revisions of one
capture (`pending` to `stored`, or to `uncertain`), and that alone is a reason to publish a new
revision.

`phase` is the single source of truth for finality. `pending` and `enrichment` are left exactly as
they are today.

## 3. Provisional, final and corrected

Each row is a sequence the server already produces today, with the identity it would now carry.

| Today's events for one capture | With this contract | Fixture |
| --- | --- | --- |
| `shot`, `shot_update` | r1 `provisional`, r2 `final` / `complete` | `injected_two_channels` |
| `shot` alone | r1 `final` / `complete` | none yet |
| `shot`, `shot_update` (skipped, `queue_full`), `shot_update` | r1 `provisional`, r2 `provisional`, r3 `final` / `enrichment_queue_full` | `injected_enrichment_queue_full` |
| `shot`, `shot_update` (deadline) | r1 `provisional`, r2 `final` / `enrichment_deadline` | `injected_enrichment_deadline` |
| `shot`, `shot_update` (capacity) | r1 `provisional`, r2 `final` / `enrichment_capacity` | to be written |
| `shot`, `shot_update` (worker raised) | r1 `provisional`, r2 `final` / `complete`, quality `processing_failed` | `injected_processing_failed` |
| `shot`, then the server stops | r1 `provisional`, then nothing. See section 6 | none possible |

`corrected` is reserved. The server discards late results today, so nothing produces it. If a later
change lets a late result replace a skipped final, it must arrive as `corrected` at a higher
revision.

Rules for the server:

- A revision's content never changes. A different state needs a new revision.
- After `final`, the only permitted next phase is `corrected`. After `corrected`, only a higher
  `corrected`. After `failed`, nothing.
- A `corrected` revision may withdraw a value the `final` carried. A consumer must be ready to stop
  displaying a number it had shown.

## 4. Captures that produce no shot

A new event, `capture_failed`, for a **capture** (a buffer reached processing) that produced no
shot:

```json
{
  "capture": { "...": "as above", "revision": 1, "phase": "failed",
               "acquisition": "valid", "storage": "stored" },
  "failure": {
    "stage": "detection",
    "reason": "no_ball_detected",
    "detail": "processing returned no shot",
    "legacy_reason": "processing_failed"
  }
}
```

| `stage` | `reason` | `acquisition` | What happened |
| --- | --- | --- | --- |
| `acquisition` | `buffer_not_returned`, `buffer_truncated` | `missing` or `invalid` | The radar did not hand over a usable buffer |
| `detection` | `no_ball_detected` | `valid` | The buffer is good and processing found no shot in it |
| `processing` | `processing_error` | `valid` | The server raised while turning a good buffer into a shot |
| `storage` | never a failure stage | any | A storage problem alone never makes a `capture_failed`. It is reported in `capture.storage` on whatever event the capture produces |

- `capture_failed` is terminal and carries no `shot`. Its revision is 1, or higher only if
  `storage` changed after it was first sent.
- `legacy_reason` repeats the `reason` of the matching `trigger_diagnostic`, so the two can be
  joined. `trigger_diagnostic` itself is unchanged apart from gaining `trigger_id`. A consumer uses
  one stream or the other, not both.
- **Rejected triggers get no `capture_failed`.** They stay in `trigger_diagnostic` only.
- **The cause is not named without evidence.** `no_ball_detected` says what processing found. It
  does not say "noise".
- **Diagnostics only.** A `capture_failed` is never a shot. It is excluded from shot counts,
  distance averages, dispersion and calibration.
- Failure of the slower hardware only is not a `capture_failed`. The shot exists and its angle is
  absent. That stays in `shot.launch_angle_vertical_quality` (fork PR #3) on a `final`.

The two things the brief asks to keep apart:

- **Missing raw buffer:** `acquisition` is `missing` or `invalid`. There is nothing to reprocess.
- **Missing shot result:** `acquisition` is `valid` and the event is `capture_failed`. If
  `storage` is `stored`, the evidence can be replayed offline.

### What can never be reported

**A swing that nothing detected produces no event of any kind.** The server cannot know it
happened. Silence means unknown. Nothing in this contract may be read as "the player swung and we
missed it".

Equally, `capture_failed` does not say a swing occurred. It says a trigger fired and its buffer
held no shot. With a sound trigger, a dropped club, a shout or a neighbouring bay can do that.
Agreed wording for a consumer: **"Trigger received. No ball detected."** For the other stages, name
the stage.

Only an independent sensor that establishes a swing took place could justify a "missed swing"
report. That would be a separate, later proposal with its own event and its own evidence field.

## 5. Duplicates, conflicts, reconnect and replay

### What is promised

**Convergence on the latest state of every capture in the current session.** Not delivery of every
event. The server keeps no replay log and there is no retention window. A consumer that was away
may never see an intermediate revision; it will see the latest one in the next snapshot. Fixtures
that deliver events twice or out of order exist to prove a consumer tolerates them, not because the
server promises to redeliver.

### The consumer's rules, in order

Apply the first rule that matches.

1. **No `capture` block.** Legacy server. Handle as today. Identity and origin are unknown; nothing
   can be deduplicated, and the shot is ineligible for calibration or any accuracy record.
2. **`boot_id` is not the current one.** Stale. Ignore. (The current `boot_id` is the one in the
   most recent snapshot.)
3. **`capture_id` is retired** (deleted, cleared, or from a closed session). Ignore. A late replay
   must not bring a removed shot back.
4. **First event for this `capture_id`.** Its `origin` must match the session's origin from the
   snapshot. If it does, store it, whatever its phase or revision: a `corrected` or `final`
   received before its `provisional` is simply the current state. If it does not, quarantine the
   capture.
5. **Same revision, identical content.** Ignore. This is an ordinary duplicate, including a
   duplicate `capture_failed`.
6. **Same revision, different content, or a different `origin` at any revision.** Quarantine the
   capture: stop displaying it, exclude it everywhere, record a contract violation.
7. **Lower revision than held.** Ignore.
8. **Higher revision, and the held state is `failed`.** Accept only if it is also `failed` (a
   storage update). Otherwise quarantine.
9. **Higher revision, and the held state is `final` or `corrected`.** Accept only if the incoming
   phase is `corrected`. Otherwise quarantine.
10. **Higher revision, held state `provisional`.** Replace.

A quarantined capture stays quarantined until the next snapshot, which replaces it.

### Snapshot

`session_state` gains, additively:

```json
"capture_state": {
  "schema": 1,
  "boot_id": "…", "session_uuid": "…", "origin": "physical",
  "as_of_sequence": 1042,
  "captures": [
    { "capture": { "capture_id": "…:16", "revision": 2, "phase": "final", "…": "full block" } },
    { "capture": { "capture_id": "…:17", "revision": 1, "phase": "failed", "…": "full block" },
      "failure": { "stage": "detection", "reason": "no_ball_detected", "…": "full payload" } }
  ],
  "retired": ["…:9", "…:12"]
}
```

- `captures` holds the **full latest `capture` block** of every live capture, and the full
  `failure` payload for failed ones. Shots keep their data in `shots`, each with the same block.
- `retired` lists every `capture_id` removed in this session. It is kept for the life of the
  session.
- **The snapshot is authoritative as of `as_of_sequence`.** It replaces the consumer's whole view
  of the session. It is sent to one client and does not consume a `sequence` number.
- **Resynchronising.** From the moment a consumer asks for a snapshot until it arrives, it buffers
  broadcast events. It then applies only those with `sequence` greater than `as_of_sequence`,
  through the rules above. The server builds the snapshot and reads `as_of_sequence` under one
  lock, so no event falls between them.

### Sequence

`sequence` counts events on the broadcast feed that carry a `capture` block or remove a capture
(`capture_removed`, below). A consumer that sees a jump asks for a snapshot. It is meaningless
across a change of `boot_id`.

### Removals

Today a web client learns of a deletion only by receiving a whole new `session_state`. That stays.
Added: a broadcast `capture_removed` event, `{ "capture_ids": [...], "reason": "deleted" |
"cleared", "sequence": n }`, sent for both a single deletion and a clear, so removals are ordered
with everything else. `shot_deleted` and `session_cleared` are unchanged.

## 6. Server restarts and session resets

| Event | `boot_id` | `session_uuid` | `trigger_id` | Consumer action |
| --- | --- | --- | --- | --- |
| Reconnect, same process | Same | Same | Continues | Request a snapshot and resynchronise |
| Server restart | **New** | **New** | Restarts at 1 | Close the old session and retire its captures. Any capture left `provisional` is marked **interrupted** locally. It is never completed, never guessed, and never shown as a result |
| Operator starts a new session | Same | **New** | Restarts at 1 | As above. A capture still `provisional` when the session changed stays with its old `session_uuid`; the server finishes it under that identity or abandons it, and never moves it to the new session |
| Operator clears a profile's rows | Same | Same | Continues | Retire the captures named by `capture_removed` |
| Operator deletes one shot | Same | Same | Continues | Retire that capture. Its `capture_id` is never reused |

"Interrupted" is a consumer-side state, because a server that has stopped cannot announce it. The
server's part is to make it detectable: a new `boot_id` and `session_uuid` in the first snapshot
after restart.

## 7. Synthetic and physical captures

- `origin` is set where the capture enters the server and copied to every revision.
- A session is wholly one origin, stated in `capture_state.origin`. The server refuses to start a
  scenario player in a session that has physical captures, and the reverse.
- **Origin must come from the server before anything is trusted as physical.** A consumer learns
  the session's origin from a snapshot before admitting the first event (rule 4). An event with no
  `capture` block has unknown origin (rule 1) and is never treated as physical evidence.
- A synthetic capture never becomes physical, whatever is done to it afterwards, including being
  stored, exported, re-imported or replayed.
- A consumer never uses a synthetic or unknown-origin capture in an accuracy record or a
  calibration.
- Today's mock monitor will set `origin: "synthetic"` with `level: 2`. Its `mode: "mock"` stays
  where it is.

## 8. Compatibility

| Existing consumer | Effect |
| --- | --- |
| Kiosk UI (`ui/`) | None. It reads `shot`, `stats`, `pending`, `enrichment`. It will not subscribe to the new events |
| Phone transports (BLE, network stream) | None. Their `event_id` and catch-up rules are separate and unchanged |
| Session log | Same `session_uuid` and `trigger_id` as the wire, so a log line and an event can be matched |
| Simulator connectors | None |
| AYRLOFT application | Replaces its invented `revision` and `capture_failed` with these |

Nothing is removed, renamed or retyped. A test will assert that every key present on `shot`,
`shot_update` and `session_state` before the change is present and equal after it, for every
scenario fixture.

## 9. Decisions

| Question | Codex | Outcome |
| --- | --- | --- |
| Nested block or flat fields? | Nested `capture` block | Agreed |
| Capture identity? | `session_uuid:trigger_id`, original trigger identity kept across log and wire, gaps allowed | Agreed; section 1 revised |
| Separate failure event? | Yes, only for captures that produce no shot; a failed enrichment stays a final shot | Agreed; section 4 |
| Report captures with no ball? | Yes, to diagnostic consumers; out of counts, averages and calibration; do not call it noise | Agreed; section 4 |
| Keep `sequence`? | Yes, on the ordered feed, with an atomic snapshot watermark; snapshots consume no numbers; removals included | Agreed; section 5 |
| Never claim an undetected swing? | Agreed. Silence is unknown. "Trigger received. No ball detected." | Agreed; section 4 |

Open for Codex in revision 2:

1. `capture_removed` as a new broadcast event, or is the existing full `session_state` after a
   deletion enough once it carries `retired` and `as_of_sequence`?
2. Is latest-state convergence, with no replay log, an acceptable promise for AYRLOFT? It is far
   less to build and to get wrong than at-least-once delivery.
3. `completion` as a field on `capture`, or should the deadline and capacity paths instead start
   emitting the existing `enrichment` key the way the queue-full path does? The second changes an
   existing payload, so I prefer the first.

## 10. Tests the implementation must carry

From the review, in addition to one test per row of sections 3 to 6:

- Mock and physical sessions cannot mix; a first event is refused until origin is known.
- A new session started while a capture is still `provisional`.
- Logging disabled: identities are still issued, `storage` is `disabled`.
- A write that ends uncertain: `storage` is `uncertain`, the shot is still published.
- A snapshot taken while live updates cross it: nothing lost, nothing applied twice.
- A `corrected` revision replayed twice; a `corrected` received before its `provisional`.
- A capture deleted while the consumer is offline; a late replay after a clear.
- Reported triggers 1 (capture), 2 (rejected), 3 (capture): the wire shows 1 and 3 and no consumer
  reports a loss.
- All three skip sequences, and a worker that raises.
- Every existing payload unchanged for every scenario fixture.

## 11. What implementing it would touch

For scoping only; not started.

- A new identity service owning `boot_id`, `session_uuid`, the trigger counter and per-capture
  revisions; `session_logger.py` reads from it (changes PR #2's `next_trigger_id`).
- `server.py`: build the `capture` block where events are emitted; emit `capture_failed` beside the
  existing `trigger_diagnostic`; emit `capture_removed`; extend `session_state` under one lock with
  the sequence counter.
- `rolling_buffer/monitor.py`: pass acquisition and storage outcomes, which it already
  distinguishes for the session log, to the event code.
- Depends on fork PR #2 (`trigger_id`) and PR #3 (quality evidence).
