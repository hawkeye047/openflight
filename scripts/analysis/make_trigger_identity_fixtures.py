#!/usr/bin/env python3
"""Write synthetic session logs covering every trigger outcome.

Drives the real capture loop and the real SessionLogger with made-up 4,096-pair
I/Q buffers, so the records have exactly the shape a Pi would write. Nothing
here is a measurement: the buffers are random numbers, the speeds are invented,
and no radar, trigger or disk fault was physically involved.

    uv run python scripts/analysis/make_trigger_identity_fixtures.py OUT_DIR

Writes three files:

    all_outcomes.jsonl      one session, every outcome below
    split_block_a.jsonl     the same session cut in two, header kept in both
    split_block_b.jsonl
    second_session.jsonl    another session, so trigger IDs repeat under a new UUID

Outcomes in order (trigger_id): 1 shot, 2 shot with unknown ball time,
3 reply that never parsed (no buffer), 4 rejected at the trigger (buffer),
5 validation failure at 9.5 mph (buffer), 6 processing failed (buffer),
7 processing error (buffer), 8 processing failed with its buffer write lost,
9 shot with its buffer write lost, 10 shot.

Shots also write shot_detected with the same trigger_id. Camera and angle
records are written by the server and are not produced here.
"""

import json
import random
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import openflight.session_logger as session_logger_module
from openflight.launch_monitor import Shot
from openflight.rolling_buffer import IQCapture, RollingBufferMonitor
from openflight.rolling_buffer import monitor as monitor_module
from openflight.session_logger import SessionLogger

OUTCOMES = [
    ("shot", None),
    ("shot_unknown_ball_time", None),
    ("parse_failed", None),
    ("rejected", None),
    ("validation", None),
    ("failed", None),
    ("error", None),
    ("failed", "failed_capture"),
    ("shot", "rolling_buffer_capture"),
    ("shot", None),
]


class _Loose:
    """Attribute bag whose unset attributes read as None."""

    def __init__(self, **values):
        self.__dict__.update(values)

    def __getattr__(self, _name):
        return None


def _buffer(rng, clipped=False):
    i_samples = [2048 + rng.randint(-600, 600) for _ in range(4096)]
    q_samples = [2048 + rng.randint(-600, 600) for _ in range(4096)]
    if clipped:
        i_samples[1700] = 4095
        q_samples[1701] = 0
    return i_samples, q_samples


def write_session(log_dir: Path, outcomes, seed: int) -> Path:
    """Run one synthetic session through the real capture loop."""
    rng = random.Random(seed)
    logger = SessionLogger(log_dir=log_dir, location="synthetic", enabled=True)
    logger.start_session(
        mode="rolling-buffer",
        trigger_type="sound",
        firmware_version="synthetic",
        config={"synthetic_fixture": True, "transmit_power": 0},
    )
    real_file = logger._session_file  # pylint: disable=protected-access
    state = {"lose": None, "step": -1}

    class Disk:
        """Loses the one write the current outcome says to lose."""

        @staticmethod
        def write(line):
            if state["lose"] and f'"type": "{state["lose"]}"' in line:
                state["lose"] = None
                raise OSError(28, "No space left on device (synthetic)")
            return real_file.write(line)

        flush = staticmethod(real_file.flush)
        close = staticmethod(real_file.close)

    logger._session_file = Disk()  # pylint: disable=protected-access
    monitor = RollingBufferMonitor(port=None, trigger_type="sound")
    monitor.radar = _Loose(commanded_transmit_power={"level": 3, "command": "P3", "status": "sent"})
    monitor_module.get_session_logger = lambda: logger
    session_logger_module.get_session_logger = lambda: logger
    monitor_module.time.sleep = lambda _delay: None
    monitor._report_ops243_settings()  # pylint: disable=protected-access

    class Trigger:
        """Hands the capture loop one synthetic radar reply per outcome."""

        def __init__(self):
            self.pending = []

        def wait_for_trigger(self, **_kwargs):
            while True:
                state["step"] += 1
                if state["step"] >= len(outcomes):
                    monitor._running = False  # pylint: disable=protected-access
                    return None
                kind, lose = outcomes[state["step"]]
                state["lose"] = lose
                start = 900.0 + state["step"] * 20
                clipped = kind in ("validation", "failed")
                i_samples, q_samples = _buffer(rng, clipped)
                capture = IQCapture(
                    sample_time=start,
                    trigger_time=start + 0.1024,
                    i_samples=i_samples,
                    q_samples=q_samples,
                )
                if kind == "parse_failed":
                    self.pending.append(
                        {"accepted": False, "reason": "parse_failed", "response_bytes": 1800}
                    )
                    return None
                if kind == "rejected":
                    self.pending.append(
                        {
                            "accepted": False,
                            "reason": "no_outbound_speed",
                            "response_bytes": 52000,
                            "capture": capture,
                        }
                    )
                    return None
                self.pending.append(
                    {"accepted": True, "reason": "accepted", "response_bytes": 52000}
                )
                return capture

        def drain_diagnostics(self):
            pending, self.pending = self.pending, []
            return pending

        @staticmethod
        def reset():
            return None

    class Processor:
        """Returns the invented result each outcome calls for."""

        @staticmethod
        def process_capture(*_args, **_kwargs):
            kind = outcomes[state["step"]][0]
            if kind == "failed":
                return None
            if kind == "error":
                raise RuntimeError("synthetic processing error")
            unknown = kind == "shot_unknown_ball_time"
            return _Loose(
                ball_speed_mph=9.5 if kind == "validation" else 150.0 + state["step"],
                ball_timestamp_ms=4096 / 30000 * 500 if unknown else 57.6,
                ball_timestamp_source="none" if unknown else "strongest_ball_frame",
                timeline=_Loose(readings=[]),
            )

    monitor.trigger = Trigger()
    monitor.processor = Processor()
    monitor._create_shot = lambda processed: (  # pylint: disable=protected-access
        None
        if processed.ball_speed_mph < 15
        else Shot(ball_speed_mph=processed.ball_speed_mph, timestamp=datetime.now())
    )
    monitor._diagnostic_callback = None  # pylint: disable=protected-access
    # The server writes shot_detected from this callback in production.
    monitor._shot_callback = logger.log_shot  # pylint: disable=protected-access
    monitor._running = True  # pylint: disable=protected-access
    monitor._capture_loop()  # pylint: disable=protected-access

    path = logger.session_path
    logger._session_file = real_file  # pylint: disable=protected-access
    logger.end_session()
    return path


def split(lines, first_ids):
    """Cut one session in two by trigger ID, keeping the header in both."""
    header = [
        line for line in lines if json.loads(line)["type"] in ("session_start", "radar_settings")
    ]
    body = [line for line in lines if "trigger_id" in json.loads(line)]
    part_a = [line for line in body if json.loads(line)["trigger_id"] in first_ids]
    part_b = [line for line in body if json.loads(line)["trigger_id"] not in first_ids]
    return header + part_a, header + part_b


def main(out_dir: Path):
    """Generate all fixture files into out_dir."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as scratch:
        first = write_session(Path(scratch) / "a", OUTCOMES, seed=7).read_text().splitlines()
        second = write_session(Path(scratch) / "b", OUTCOMES[:2] + OUTCOMES[5:6], seed=11)
        (out_dir / "all_outcomes.jsonl").write_text("\n".join(first) + "\n")
        part_a, part_b = split(first, first_ids={1, 2, 3, 4, 5})
        (out_dir / "split_block_a.jsonl").write_text("\n".join(part_a) + "\n")
        (out_dir / "split_block_b.jsonl").write_text("\n".join(part_b) + "\n")
        (out_dir / "second_session.jsonl").write_text(second.read_text())


if __name__ == "__main__":
    main(Path(sys.argv[1]))
