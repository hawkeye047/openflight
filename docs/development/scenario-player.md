# Scenario player

Fork only. Synthetic data only.

The scenario player runs the shot pipeline without hardware and writes the
events it produces as reproducible fixtures. It exists so the AYRLOFT
application can be tested against what this server really emits, instead of
against a guess.

**Nothing it produces is evidence of accuracy.** The synthetic signal is one
ideal point target. It has no hands, shaft, club head, net or clutter, and no
horizontal channel.

## Run it

```bash
uv run python -m openflight.scenario tests/fixtures/scenario_player
uv run pytest tests/test_scenario_player.py -q
```

The first command rewrites every fixture. The test fails if any fixture
differs from what the code produces, so a change to the pipeline that alters
an event shows up as a diff.

## Three levels

Each fixture belongs to exactly one level, named in its file name, in every
record (`level`) and in `manifest.json`.

| Level | Name | What is real | What is supplied |
| --- | --- | --- | --- |
| 1 | `raw_*` | OPS243 signal processing and shot creation; the IWR6843 angle estimator; the runtime's speed cross-check and recovery search; the server's shot pipeline, speed correction, quality evidence, ordering and finalization; event serialization | Synthetic I/Q for the speed radar and a synthetic three-transmitter dump for the angle radar |
| 2 | `injected_*` | The server's shot pipeline, speed correction, quality evidence, enrichment queue, ordering and finalization; event serialization | A finished `Shot` and a finished angle-radar result |
| 3 | `replayed_*` | Nothing is processed | Events recorded at level 2, delivered again with a scripted fault |

### What each level bypasses

**Level 1 bypasses:**

- the sound trigger and GPIO edge;
- serial transport to both radars;
- the OPS243 capture loop, including which triggers it accepts and rejects;
- the IWR6843 firmware, the UART dump and the matching of a capture to an impact by time;
- camera capture and the inclinometer;
- session logging to disk;
- real clutter and real club geometry;
- the horizontal (TX2) channel, which the synthetic signal does not model, so
  horizontal launch is always absent.

**Level 2 bypasses** all of that, and also:

- OPS243 signal processing and shot creation;
- the IWR6843 angle estimator;
- the runtime's speed cross-check and recovery search;
- club-path estimation.

**Level 3 bypasses** all of that, and also the server's shot pipeline. It only
re-delivers recorded events.

At every level the WebSocket itself is replaced by a recorder, phone
transports are switched off, and the hardware monitor is replaced by a stand-in
that only keeps the list of shots.

## Fixture format

One JSON object per line:

| Key | Meaning |
| --- | --- |
| `seq` | Position in the file, from 1 |
| `at_ms` | Scripted time since the scenario began. **Scripted, not measured**: 4,500 ms stands for the angle-radar dump, and says nothing about real latency |
| `kind` | `event`, `transport` or `note` |
| `event`, `payload` | For `event`: exactly what the server passed to `socketio.emit` |
| `action` | For `transport`: `disconnect` or `reconnect` |
| `note` | For `note`: something that produced no event |
| `level` | 1, 2 or 3 |
| `delivered` | `false` for an event the server emitted while the client was away |

Shot timestamps are fixed, so a file is the same on every run.

## Scenarios

| Scenario | Shows |
| --- | --- |
| `raw_normal_iron`, `raw_normal_fast` | A provisional `shot` followed by a final `shot_update` |
| `raw_floor_reflection` | An angle biased by a floor reflection that still passes every gate |
| `raw_speed_dispute_adc_dump` | The two radars disagree on speed and recovery cannot run: the angle is withheld |
| `raw_speed_dispute_snapshot_dump` | The same disagreement where the real recovery search does run |
| `raw_ops_noise_only` | An accepted trigger with nothing in the buffer: **no event at all** |
| `raw_truncated_angle_dump` | A damaged angle-radar dump: processing fails, the shot survives |
| `injected_two_channels`, `injected_single_channel` | The same status with two channels and with one |
| `injected_speed_dispute`, `injected_impact_time_recovery`, `injected_rejected` | The other estimator outcomes |
| `injected_no_capture`, `injected_invalid_capture`, `injected_processing_failed` | Missing and failed angle-radar data |
| `injected_delayed_result` | The final event 15 seconds after the provisional one |
| `injected_enrichment_queue_full` | More shots than the queue holds, through the server's own skip path |
| `replayed_duplicate_delivery` | Every event delivered twice |
| `replayed_out_of_order` | The final event before the provisional one |
| `replayed_disconnect_before_final` | The client misses the final event and reconnects to `session_state` |

## What level 1 showed

These are observations of the unmodified algorithms on ideal input. They are
recorded in the fixtures and pinned by tests as behaviour, not as requirements.

1. **The recovery search accepted a track at a speed the data does not hold.**
   In `raw_speed_dispute_snapshot_dump` the dump contains one 100.7 mph target
   and the speed radar reports 130 mph. The search returned
   `accepted_ops_guided_single_channel` with a 130.1 mph track, and the server
   published its angle as a radar measurement. Whether this is an artefact of a
   single ideal target or would happen on real captures is unknown.
2. **Two agreeing channels do not rule out a biased angle.** A floor reflection
   at 0.6 of the direct signal moved the angle from 18.3 to 20.6 degrees with
   two channels still agreeing and status `accepted`.
3. **Real channel names are `channel_two8_deg` and `channel_four4_path_tdm_deg`.**
   The level 2 fixtures and the earlier `radar_quality` fixtures use the
   shorthand `two8` and `four4_path_tdm`. A consumer must not depend on either
   spelling.
4. **An accepted trigger with an empty buffer is silent on the wire.**
5. **A final `shot_update` carries no `pending` key**, and a shot whose
   enrichment was skipped receives two `shot_update` events, neither marked as
   the last. See `docs/reference/event-contract-proposal.md` on the
   `claude/event-contract` branch.

## Rules

- The player changes no algorithm, threshold or setting. If synthetic input
  makes an algorithm do something odd, the fixture records it.
- Synthetic fixtures never enter an accuracy record or a calibration.
- A new scenario states its level, and the manifest states what that level
  bypasses.
