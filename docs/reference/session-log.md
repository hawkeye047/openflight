---
icon: lucide/file-json
---

# Session Log Schema

Every session writes a JSON Lines file to
`~/openflight_sessions/session_<timestamp>.jsonl` (override with `--log-dir`,
disable with `--no-logging`).

One JSON object per line. Every entry carries at least:

```json
{"ts": "2026-08-23T14:31:07.882431", "type": "shot_detected", "...": "..."}
```

| Field | Meaning |
| --- | --- |
| `ts` | ISO 8601 local timestamp |
| `type` | Entry type, from the table below |

Everything else is type-specific and merged into the same object — entries are
flat, not nested under a payload key.

## Entry types

Written by `src/openflight/session_logger.py`.

### Session lifecycle

| Type | Written when |
| --- | --- |
| `session_start` | Session opens. Carries the session metadata block. |
| `session_end` | Session closes. Carries the summary. |
| `connection` | A radar connects — port, firmware, negotiated baud. |
| `ops_clock_sync` | OPS243 clock synchronisation summary. |
| `config_change` | Runtime configuration changed, with its source. |
| `error` | An error, with optional context. |

### Shots and readings

| Type | Written when |
| --- | --- |
| `shot_detected` | A shot is measured. Ball speed, club speed, spin, angles, carry. |

### Capture data

| Type | Written when |
| --- | --- |
| `trigger_event` | Trigger accepted or rejected, with latency. |
| `rolling_buffer_capture` | Raw OPS243 I/Q samples — 4,096 each. |
| `rejected_capture` | Raw OPS243 I/Q of a trigger rejected as not a shot (`reason` as in its `trigger_event`, which it precedes). At most 200 per session; `session_end` stats count `rejected_captures_logged` and `rejected_captures_skipped`. |
| `failed_capture` | Raw OPS243 I/Q of an accepted trigger whose processing produced no shot. `reason` matches its `trigger_event` (`processing_failed`, `shot_validation_failed` or `processing_error`), which it precedes. Written once per such capture with no per-session cap, so a saturation or signal audit never loses the captures most likely to matter. Carries `sample_count`, `sample_rate_hz` and the host trigger timing; `ball_speed_mph` is the processor's rejected value, never a shot speed. `failed_index` numbers attempts, so a gap marks a buffer whose write did not succeed. `session_end` stats count `failed_captures_logged` (write and flush both confirmed), `failed_captures_write_failed` (not in the file) and `failed_captures_write_uncertain` (written, flush failed, never retried). If a later error interrupts the same capture, its `trigger_event` still carries the reason already written here. |
| `camera_capture` | High-speed camera clip metadata and its correlated shot. |
| `iwr6843_capture` | IWR6843 L3 dump for a shot. |
| `kld7_buffer` | K-LD7 frame timing and selected angle metadata (deprecated hardware). |

### Trigger identity

Records about one physical trigger share `(session_uuid, trigger_id)`. `session_start` carries the session's UUID and `trigger_identity_version: 1`. `trigger_id` starts at 1 in each session and only increases. In sound-trigger mode it is reserved when the first byte of a radar reply arrives, and that reply always ends in exactly one `trigger_event`, whatever happens to it. An idle timeout with no reply reserves nothing. The hardware and speed triggers have no first-byte callback; their ID is allocated when the trigger reports the reply.

Beyond the usual reasons, a `trigger_event` can carry `reply_not_completed` (the reply began and the read failed or returned nothing), `trigger_error` (an error after the reply arrived and before any other outcome was reported) or `monitor_stopped` (a capture was in hand when the monitor stopped). None of these has a saved buffer.

| Record | Carries |
| --- | --- |
| `trigger_event` | Exactly one per `trigger_id`. |
| `rolling_buffer_capture`, `rejected_capture`, `failed_capture` | At most one per `trigger_id`. A `trigger_id` with an event and no buffer has no saved I/Q. Each also carries `sample_count`, `sample_rate_hz`, `ops243_commanded` and `ops243_readback`. |
| `shot_detected`, `camera_capture`, `iwr6843_capture` | The `trigger_id` of the swing they belong to. |

`rolling_buffer_capture.ball_timestamp_source` is `strongest_ball_frame`, `closest_speed_frame` or `none`. With `none` the processor found no outbound frame and `ball_timestamp_ms` is `null`.

`radar_settings` is written after `session_start` and whenever the evidence changes: at startup, on a transmit-power change from the config handler, and on reinitialization. `ops243_commanded.transmit_power` records the last command attempt: `{"level": 3, "command": "P3", "status": "sent", "radar_reply_raw": "..."}`. `sent` means every byte was written and a reply was read; `radar_reply_raw` is the radar's uninterpreted reply to that command, cut to 200 characters. Three other statuses each carry `error`, `hardware_state: "unknown"` and `last_sent`, the last command whose bytes all went out: `send_failed` (the write raised), `send_incomplete` (the port reported fewer bytes than the command, for example 1 of 2), and `sent_reply_failed` (every byte was written, then reading the reply raised). Every record also carries `phase` (`write`, `reply` or `complete`), `bytes_expected`, `bytes_written` and `write_verified`, which is false when the port reported no byte count. No command is retried and no status is a readback. On a radar buffer these fields are the snapshot taken when that buffer's reply began arriving, so a later command never changes them. `ops243_readback` is what the radar reported; today it is always `{"available": false, "reason": "readback_not_implemented"}`. The legacy `session_start.config.transmit_power` is unchanged and is neither of these. Records written outside a session, or by an older build, have no `trigger_id`.

A failed write to the session log never stops the capture loop. While writes are failing, `session_end` stats count `write_failures`, the logger prints one `STORAGE ERROR` line, and each published trigger diagnostic carries `storage_error` with the error text until a write succeeds again.

### Outbound and system

| Type | Written when |
| --- | --- |
| `sim_send` | A shot was forwarded to a simulator. |
| `sim_status` | Simulator connection status changed. |
| `sim_player` | Player state — target, handedness, club. |
| `power_status` | Battery and external-power status. |

## Size

Raw capture entries dominate. A session with a few hundred shots produces a
file in the tens of megabytes because `rolling_buffer_capture` stores 8,192
samples per shot. A range with neighbours' impacts adds up to about 10 MB
of `rejected_capture` entries (200 at ~52 KB).

This is deliberate — those captures are what make offline estimator work
possible without re-hitting balls. See
[spin replay](../development/spin-replay.md).

[Cloud sync](../using/cloud-sync.md) strips the raw ADC entries before upload;
that filtering is **required** by the wire contract, not optional — see the
[cloud uploader spec](cloud-uploader-spec.md).

## Querying

Locally, `jq` is usually enough:

```bash
# Every shot's ball speed
jq -r 'select(.type=="shot_detected") | .ball_speed' session_*.jsonl

# Trigger rejects and why
jq -r 'select(.type=="trigger_event" and .accepted==false)' session_*.jsonl
```

For LogQL queries against shipped logs, see
[observability](../using/observability.md#querying-session-data).

## Related

- [Observability & log shipping](../using/observability.md)
- [Cloud uploader contract](cloud-uploader-spec.md)
