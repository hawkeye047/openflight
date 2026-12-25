# OPS-Guided Vertical Recovery

The production runtime keeps frozen LCMF-v1 as its first pass, then performs a
bounded second pass when the selected TI range track differs from OPS ball
speed by more than 15% or LCMF withholds an angle. Speed-consistent first-pass
results are never revisited.

## Approach

The recovery search generates burst- and window-MTI range walks and uses only
radar/OPS observables:

- TI range-track speed relative to OPS ball speed
- range-track support, span, and fit residual
- multi-frame LCMF evidence
- agreement between the independent `two8` and `four4_path_tdm` models

Near-duplicate RANSAC lines are collapsed before at most eight candidates pass
through unchanged LCMF. A dual-model result outranks a single-model result. A
single-model recovery remains available when no corroborated candidate
survives, but its existing `single_channel` flag keeps UI confidence lower.
Results at or below 2 degrees are rejected as collapsed spatial solutions.

TrackMan launch angle is never passed to candidate generation or ranking.

## 53-Bin Holdout, 2026-08-11

The replay corpus contained 79 TrackMan-aligned 53-bin captures:

| Dataset | Baseline coverage | Baseline MAE | Recovery coverage | Recovery MAE |
|---|---:|---:|---:|---:|
| July 22 | 19/20 | 1.545 degrees | 20/20 | 1.522 degrees |
| August 9 wide IQ16 | 59/59 | 0.781 degrees | unchanged | unchanged |
| Combined | 78/79 | 0.967 degrees | 79/79 | 0.969 degrees |

The deterministic selector recovered the one naturally rejected capture at
21.702 degrees against TrackMan's 20.613 degrees, an absolute error of 1.089
degrees. Its selected track used 23 inliers across seven frames with 0.248-bin
RMS. An earlier stochastic prototype found a nearby 0.990-degree candidate;
that result is not claimed here because it changed with the random seed.

## Live Policy

- A speed-consistent accepted result remains unchanged.
- A credible OPS-matched candidate is reported as `accepted_ops_guided`.
- A one-model candidate is reported as `accepted_ops_guided_single_channel`.
- If no candidate survives, an accepted baseline remains visible as
  `accepted_track_speed_warning`; a rejected baseline remains rejected.
- Any recovery exception preserves the baseline rather than losing the shot.

## Carry eligibility in this fork

`accepted_track_speed_warning` means the recovery search found nothing: the TI
range-track speed still differs from OPS ball speed by more than 15%, the track
speed needed for the comparison is missing, or the search itself failed. The
runtime keeps that first-pass angle visible under the warning label.

The server does not use such an angle for the shot. It is treated like any
other withheld radar result:

- The shot keeps its OPS ball speed and raw speed.
- `launch_angle_vertical` falls back to the estimate, with source `estimated`.
  The ball-speed cosine correction then uses that estimate, and calculated
  spin does not run because it requires a measured angle.
- The withheld angle and its status remain in the `iwr6843_capture` log entry,
  and the trigger status row reports `rejected` with reason
  `track_speed_disagreement_unresolved` and the angle.
- An accepted status the server does not recognise is withheld the same way.

Other accepted results (`accepted`, `accepted_ops_guided`,
`accepted_ops_guided_single_channel`, `accepted_low_confidence_recovery`) are
used as before. `--allow-track-speed-warning` exempts the one named warning
and nothing else: an unrecognised accepted status stays withheld with the flag
set.

A result object with no `status` attribute at all is still used. That path
exists only for callers and test doubles that predate statuses; the real
estimator always sets one. Such a result reports no status, no recovery
history and unknown channel support, so it claims no corroboration.

This is a gate on an existing label and adds no recovery logic. How often the
warning occurs on real captures has not been measured here.

## Radar-quality evidence on the shot event (fork only)

**The status does not say how many channels support an angle.** The estimator
sets `status` and `single_channel` independently, so a first-pass `accepted`
result can rest on one channel: either only one channel measured anything, or
two disagreed and the worse-conditioned one was dropped. Both publish as
`radar`, at lower confidence.

The fork's shot event therefore carries two additive fields. Every existing
key and value is unchanged, and both fields are `null` when not recorded.

`launch_angle_vertical_quality`:

| Key | Meaning |
|---|---|
| `schema` | `1` |
| `outcome` | `used`, `withheld`, `rejected`, `no_measurement`, `no_capture`, `invalid_capture` or `processing_failed`. `null` for the whole field when no angle radar is configured |
| `reason` | Why the angle was not used, or `null` |
| `status` | The estimator's status, verbatim |
| `angle_deg` | The radar's angle, whether or not it was used |
| `single_channel`, `channels_used`, `component_std_deg`, `n_frames` | The estimator's own channel evidence |
| `channel_support` | `multiple`, `single`, `conflicting` (the flag and the list disagree) or `unknown` |
| `recovery` | `none`, `ops_guided`, `impact_time`, `unresolved`, or `null` for an unrecognised status |
| `track_speed_mph`, `ops_ball_speed_mph` | The two speeds the runtime compared |
| `speed_warning_overridden` | `true` when `--allow-track-speed-warning` let a disputed angle through |

`ball_speed_correction`:

| Key | Meaning |
|---|---|
| `applied` | Whether the cosine correction ran |
| `reason` | `disabled` or `no_launch_angle` when it did not |
| `radial_mph` | The uncorrected OPS reading. On the shot event it is rounded exactly like `ball_speed_raw_mph`, so the two are always equal |
| `launch_angle_deg`, `launch_angle_source` | The angle that corrected the speed and where it came from |
| `ball_distance_ft`, `ball_above_radar_ft` | The geometry used |

These fields record evidence. They do not change `launch_angle_vertical`, its
source or confidence, or upstream's `carry_spin_adjusted`. Whether a consumer
shows a carry is its own decision. Serialized examples for every outcome are
in `tests/fixtures/radar_quality/`. One of them, `accepted_two_channels_unrounded`, uses values that do not
land on round numbers, as real captures do not.

## Validation

On the August 9 TrackMan-aligned corpus, the live trigger policy leaves the
known-good 53-bin distribution effectively unchanged while recovering the one
offline rejection:

| Dataset | Coverage | MAE | P50 | P75 | P90 |
|---|---:|---:|---:|---:|---:|
| Wide 53-bin IQ16 | 100% | 0.856 degrees | 0.700 | 1.055 | 1.753 |
| All August 9 captures | 100% | 1.788 degrees | 1.019 | 2.625 | 4.339 |

The 2026-08-14 low-mounted enclosure session exposed the intended failure
mode: several first-pass tracks were 20-38% faster than OPS. The second pass
changed shot 6 from 10.66 degrees on a 128.0 mph TI track to a lower-confidence
16.80 degrees on a 97.1 mph track matching OPS. Its `two8` model remained
collapsed, so a future camera observation can arbitrate that single-model
recovery rather than the radar claiming unsupported certainty.

## Remaining Risk

- Only one naturally rejected 53-bin TrackMan capture was available.
- A speed-matched ghost can still exist, especially with a very low antenna
  height and strong floor multipath.
- Single-model values need camera or additional truth validation.
- Recovery adds processing only to suspicious shots; on the August 14 Mac
  replay those shots required approximately 2-3 seconds beyond baseline.

Treat the `ops_guided_single_channel` status as a lower-confidence measured
angle, not equivalent evidence to a corroborated LCMF result.

## Offline Usage

```bash
uv run python scripts/analysis/replay_iwr6843_low_confidence.py \
  ~/openflight_sessions/session_a.jsonl \
  ~/openflight_sessions/session_b.jsonl \
  --tee-m 1.626 \
  --net-m 5.131 \
  --tilt-deg 12.1 \
  --radar-height-m 0.1524 \
  --club 9i \
  --out ~/openflight_sessions/iwr6843_recovery.jsonl
```
