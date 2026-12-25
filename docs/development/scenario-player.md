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
uv run python -m openflight.scenario.sweep      # sensitivity tables, about four minutes
```

The first command rewrites every fixture. The test fails if a fixture differs
from what the code produces: structure, labels, event order and decisions must
match exactly, and floating-point values to one part in a billion. Byte equality
is not required because the last digits differ between platforms.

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
- trigger acceptance and rejection, and the capture loop itself, except in
  `raw_loop_normal` and `raw_ops_noise_only`, which run the real loop after a
  stand-in trigger that fires once;
- the IWR6843 firmware, the UART dump and the matching of a capture to an impact by time;
- camera capture and the inclinometer;
- session logging to disk;
- real clutter and real club geometry;
- the real signal level and the firmware's fixed-point scaling (see below);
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

## The synthetic signal

- One point target leaving the tee, three transmitters, 18 frames of 12 loops at
  4 ms. This is the shape of the shipped profile, not a model of any capture.
- The range FFT is rectangular, as in the firmware (`l3_dump.c` disables the
  hardware window).
- **Signal level is an assumption.** Every dump states its signal-to-noise ratio
  per chirp and receiver after the range FFT. The default is 30 dB. The real
  figure is unknown until hardware captures exist, and results below depend on it.
- **No saturation unless named.** The FFT output is scaled to stay inside int16,
  and each dump records how many I/Q components sit on an end stop
  (`iq16_endpoint_components`, zero except in the two `raw_saturated_*`
  fixtures). The scale stands in for firmware fixed-point scaling that this
  model does not reproduce.

Version 1 of the player used 400-count tones and an unscaled FFT. That clipped
about 1,560 components in every snapshot dump without saying so. Review caught it.

## Fixture format

One JSON object per line:

| Key | Meaning |
| --- | --- |
| `seq` | Position in the file, from 1 |
| `at_ms` | Scripted delivery time since the scenario began; never runs backwards. **Scripted, not measured**: 4,500 ms stands for the angle-radar dump and says nothing about real latency |
| `emitted_at_ms` | Level 3 only: when the server emitted the event, where that differs from delivery |
| `kind` | `event`, `transport` or `note` |
| `event`, `payload` | For `event`: exactly what the server passed to `socketio.emit` |
| `action` | For `transport`: `disconnect` or `reconnect` |
| `note`, `detail` | For `note`: `synthetic_input` records what a raw scenario was fed |
| `level` | 1, 2 or 3 |
| `delivered` | `false` for an event the server emitted while the client was away |

Recorded events are `shot`, `shot_update`, `session_state`, `trigger_diagnostic`
and `shot_processing`. In `trigger_diagnostic` the wall-clock fields
`latency_ms` and `timestamp` are blanked. Shot timestamps are fixed.

## Scenarios

| Scenario | Shows |
| --- | --- |
| `raw_normal_iron`, `raw_normal_fast` | A provisional `shot` followed by a final `shot_update` |
| `raw_floor_reflection` | A floor reflection at 0.6 of the direct signal: no effect on the angle |
| `raw_saturated_control`, `raw_saturated_floor_reflection` | The same pair with the output saturated: the angle moves 2.2 degrees and still passes |
| `raw_speed_within_tolerance` | Speed radar 9% above the target's speed: nothing flagged, angle 3 degrees out |
| `raw_speed_dispute_adc_dump` | Speeds disagree by 29% and recovery cannot run: the angle is withheld |
| `raw_speed_dispute_snapshot_dump` | The same where recovery runs: a 130 mph track on one channel |
| `raw_speed_dispute_multi_channel` | Speed radar says 150 mph: a 150 mph track on two channels |
| `raw_loop_normal` | A clean shot through the real capture loop, with its diagnostics |
| `raw_ops_noise_only` | A buffer with no ball, through the real capture loop |
| `raw_truncated_angle_dump` | A damaged angle-radar dump: processing fails, the shot survives |
| `injected_two_channels`, `injected_single_channel` | The same status with two channels and with one |
| `injected_speed_dispute`, `injected_impact_time_recovery`, `injected_rejected` | The other estimator outcomes |
| `injected_no_capture`, `injected_invalid_capture`, `injected_processing_failed` | Missing and failed angle-radar data |
| `injected_delayed_result` | The final event 15 seconds after the provisional one |
| `injected_enrichment_deadline` | The worker misses the 20 second deadline |
| `injected_enrichment_queue_full` | More shots than the queue holds, through the server's own skip path |
| `replayed_duplicate_delivery` | Every event delivered twice |
| `replayed_out_of_order` | The final event delivered before the provisional one |
| `replayed_disconnect_before_final` | The client misses the final event and reconnects to `session_state` |

`injected_enrichment_deadline` shortens the server's deadline constant while it
runs so the fixture builds quickly, and restores it. The scripted clock records
the shipped 20 seconds.

## What level 1 showed

Observations of the unmodified algorithms on ideal, deliberately inconsistent
input. Fixtures record them and tests pin them as behaviour, not as
requirements. None of this says how often anything happens on hardware.
`python -m openflight.scenario.sweep` reproduces every number.

### 1. The launch angle depends on the speed radar's reading

The estimator uses the speed radar's reading, not the angle radar's own track,
to remove the motion between transmitters (`lcmf.py`: "OPS measures radial speed
directly"). That is a design choice, and it means an error in that reading goes
straight into the angle. One 100.7 mph target at 18 degrees, 30 dB:

| Speed radar says | Status | Channels | Track found | Angle published |
| ---: | --- | --- | ---: | ---: |
| 90 mph | accepted | multiple | 100.5 | 15.4 |
| 95 | accepted | multiple | 100.5 | 16.8 |
| 100 | accepted | multiple | 100.5 | 18.3 |
| 105 | accepted | multiple | 100.5 | 20.0 |
| 110 | accepted | multiple | 100.5 | 21.5 |
| 115 | accepted | single | 100.5 | 18.5 |
| 120 to 145 | OPS-guided | single | 120 to 140 | 18.3 to 18.6 |
| 150 | OPS-guided | multiple | 139.5 | 15.5 |

About 0.3 degrees per mph. Inside the 15% speed gate no recovery runs and
nothing is flagged, so a 10% speed error publishes an angle 3 degrees out as an
ordinary two-channel measurement. Two agreeing channels cannot detect a wrong
speed, because both take it as an input.

### 2. The recovery search finds a track near whatever speed it is given

Outside the gate the runtime searches for a range walk within 15% of the speed
radar's reading. Given one 100.7 mph target it found one at every reading from
120 to 150 mph. At 150 mph the result carried two agreeing channels
(`accepted_ops_guided`, `multiple`), which the 60 mph repeat interval of the
transmitter-motion correction makes possible: 150 is nearly one interval above
100.7.

Where the false walks come from, in this synthetic data: detections are taken
per range gate, and the gates meet at 3.75 m. While the target is in one gate,
the strongest cell in the other is the edge cell nearest the target, lifted by
the target's spectral skirt, and it passes the signal test as a detection at a
fixed range. In the 54.5 dB case 71 of 234 detections sit on a gate-edge cell. Fixed-range detections from two
frames joined to real detections from later frames make a steeper line. The
search does not discard a maximum that sits on a gate edge.

It is not only a strong-signal effect. Guided recoveries out of five noise seeds:

| Signal-to-noise | Speed radar 130 mph | Speed radar 150 mph | of which two-channel |
| ---: | ---: | ---: | ---: |
| 54.5 dB | 5 | 5 | 5 |
| 45 | 5 | 4 | 4 |
| 40 | 5 | 0 | 0 |
| 35 | 5 | 5 | 5 |
| 30 | 5 | 5 | 5 |
| 25 | 4 | 1 | 1 |
| 20 | 5 | 0 | 0 |
| 15 | 0 | 0 | 0 |

What can be checked on the first real captures: the measured signal-to-noise
ratio, and how many detections sit exactly on a gate edge.

### 3. Saturation, not the floor reflection, moved the angle

| Signal | No reflection | Reflection at 0.6 | Difference |
| --- | ---: | ---: | ---: |
| In range | 18.49 | 18.47 | -0.02 |
| Saturated | 18.34 | 20.59 | +2.25 |

Version 1 of this document blamed the reflection. That was wrong: the estimator
handles the reflection, and the shift appears only when the output is clipped.
The saturated pair is a combined stress case and is not a model of a real floor.
It does show that a clipped capture can pass every gate with a biased angle.

### 4. A buffer with no ball is reported, as a diagnostic

Run through the real capture loop, a noise-only buffer produces
`shot_processing` (`calculating`, then `failed`) and a `trigger_diagnostic` with
`accepted: false` and `reason: "processing_failed"`. No `shot` follows. Version 1
claimed the wire was silent; it had bypassed the loop. Note that `accepted` in
that event means "produced a shot", not "the trigger was taken".

### 5. Nothing marks a final event, and three skip paths differ

- A final `shot_update` has no `pending` key.
- Queue full: an immediate `shot_update` with `enrichment.reason: "queue_full"`,
  then a second, final one with no quality block.
- Deadline missed: one final `shot_update`, with no `enrichment` key and no
  quality block. The late result is discarded.
- Real channel names are `channel_two8_deg` and `channel_four4_path_tdm_deg`.
  Level 2 fixtures use the shorthand `two8` and `four4_path_tdm`. A consumer
  must not depend on either spelling.

## Rules

- The player changes no algorithm, threshold or setting. If synthetic input
  makes an algorithm do something odd, the fixture records it.
- Synthetic fixtures never enter an accuracy record or a calibration.
- A new scenario states its level, and the manifest states what that level
  bypasses.
