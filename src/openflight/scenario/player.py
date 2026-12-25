"""Deterministic scenario player: drive the real server pipeline without hardware.

Three levels, kept apart because they prove different things:

1. ``raw``: synthetic raw radar data goes through the real signal processing,
   the real angle-radar runtime and the real server shot pipeline.
2. ``injected``: sensor *measurements* are supplied directly, and only the
   server's shot pipeline and event publishing are real.
3. ``replayed``: events recorded by level 1 or 2 are delivered again, with
   scripted transport faults. No processing runs at all.

Every record carries its level. See ``docs/development/scenario-player.md``
for exactly which stages each level bypasses.

The player never changes a processing algorithm, threshold or setting. Where a
real algorithm does something unexpected with synthetic input, the fixture
records what it did.
"""

from __future__ import annotations

import contextlib
import json
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

import numpy as np

from openflight import server
from openflight.iwr6843 import Calibration
from openflight.iwr6843.lcmf import (
    ANGLE_CORRECTION_DEG,
    LCMFResult,
    combine_channels,
    measured_channels,
)
from openflight.iwr6843.monitor import IWR6843Capture
from openflight.iwr6843.runtime import IWR6843Runtime
from openflight.launch_monitor import ClubType, Shot
from openflight.rolling_buffer.monitor import RollingBufferMonitor

from . import synth

PLAYER_VERSION = "1"
BASE_TIME = datetime(2026, 12, 25, 12, 0, 0)
BASE_EPOCH = 1798200000.0
LEVELS = {1: "raw", 2: "injected", 3: "replayed"}

# What each level does NOT exercise. Printed into the manifest beside every fixture.
BYPASSED = {
    1: [
        "sound trigger and GPIO edge",
        "serial transport to both radars",
        "the OPS243 capture loop, including trigger acceptance and rejection",
        "IWR6843 firmware, UART dump and capture matching by timestamp",
        "camera capture",
        "inclinometer",
        "session logging to disk",
        "real clutter, hands, shaft, club head and net (the signal is one point target)",
        "the horizontal (TX2) channel, which the synthetic signal does not model",
    ],
    2: [
        "everything bypassed at level 1",
        "OPS243 signal processing and shot creation",
        "the IWR6843 angle estimator",
        "the runtime's speed cross-check and recovery search",
        "club-path estimation",
    ],
    3: [
        "everything bypassed at level 2",
        "the server's shot pipeline: no shot is processed, only recorded events are delivered",
    ],
}


class _Monitor:
    """Stands in for the hardware monitor's session bookkeeping only."""

    enrichment_ms = 0

    def __init__(self) -> None:
        self.shots: list[Shot] = []

    def get_shots(self) -> list[Shot]:
        return list(self.shots)

    def get_session_stats(self) -> dict:
        return {"shot_count": len(self.shots)}


class _CaptureSource:  # pylint: disable=too-few-public-methods
    """Hands the real IWR6843 runtime a dump instead of reading a UART."""

    def __init__(self) -> None:
        self.raw: bytes | None = None
        self.error: str | None = None
        self.absent = False

    def capture_for_shot(self, impact_timestamp, timeout_s=0.0):  # pylint: disable=unused-argument
        """The one method the runtime calls on its capture monitor."""
        if self.absent:
            return None
        ts = impact_timestamp or BASE_EPOCH
        return IWR6843Capture(
            sequence=1,
            trigger_timestamp=ts + 0.01,
            completed_timestamp=ts + 4.5,
            dump_duration_s=4.5,
            raw=self.raw,
            path=Path("scenario.l3dump"),
            error=self.error,
        )


def calibration() -> Calibration:
    """The geometry the synthetic target is built for. Not a real unit's calibration."""
    cal = Calibration.identity()
    cal.tilt_rad = math.radians(synth.TILT_DEG)
    cal.tee_range_m = synth.TEE_RANGE_M
    cal.tee_ball_height_m = synth.RADAR_HEIGHT_M
    cal.meta["radar_height_m"] = synth.RADAR_HEIGHT_M
    return cal


def _measurement(status: str, channels, *, track_speed_mph: float = 101.0) -> LCMFResult:
    components, evidence = channels
    raw, used, single = combine_channels(components, evidence)
    return LCMFResult(
        status=status,
        angle_deg=raw + ANGLE_CORRECTION_DEG,
        raw_angle_deg=raw,
        components_deg=dict(components),
        n_snapshots=18,
        n_frames=5,
        component_std_deg=float(np.std(list(measured_channels(components, evidence).values()))),
        channels_used=used,
        single_channel=single,
        track_speed_mph=track_speed_mph,
    )


TWO_CHANNELS = (
    {"two8": 19.6314159, "four4_path_tdm": 20.5127183},
    {"two8": 2.1, "four4_path_tdm": 1.4},
)
ONE_CHANNEL = ({"two8": 19.6314159, "four4_path_tdm": 31.0}, {"two8": 2.1, "four4_path_tdm": None})


@dataclass
class Recorder:
    """Collects everything the server emits, with a scripted clock."""

    records: list[dict] = field(default_factory=list)
    clock_ms: int = 0

    def emit(self, event, payload=None, **_kwargs) -> None:
        """Stand-in for ``socketio.emit``: keep the public shot events."""
        if event in ("shot", "shot_update", "session_state"):
            self.add("event", event=event, payload=json.loads(json.dumps(payload)))

    def add(self, kind: str, **fields) -> None:
        """Append one transport record at the current scripted time."""
        self.records.append(
            {"seq": len(self.records) + 1, "at_ms": self.clock_ms, "kind": kind, **fields}
        )

    def note(self, text: str) -> None:
        """Record something that produced no event."""
        self.add("note", note=text)


class Player:
    """One scenario's worth of server state. Use as a context manager."""

    def __init__(self) -> None:
        self.recorder = Recorder()
        self.monitor = _Monitor()
        self.source = _CaptureSource()
        self.runtime = IWR6843Runtime(
            capture_monitor=self.source, calibration=calibration(), net_range_m=None
        )
        self._deferred: list[Callable[[], None]] = []
        self._stack = contextlib.ExitStack()
        self._shots = 0
        self._ops = RollingBufferMonitor.__new__(RollingBufferMonitor)

    # -- setup / teardown -------------------------------------------------

    def __enter__(self) -> "Player":
        server._reset_shot_sequence()  # pylint: disable=protected-access
        profile = SimpleNamespace(id="scenario", name="Scenario player")
        values = {
            "monitor": self.monitor,
            "iwr6843_runtime": self.runtime,
            "kld7_vertical": None,
            "kld7_horizontal": None,
            "camera_capture_runtime": None,
            "camera_capture_config": {"enabled": False},
            "debug_mode": False,
            "sim_connectors": [],
            "ballistics_enabled": True,
            "calculated_spin_enabled": False,
            "ball_speed_correction_enabled": True,
            "ball_speed_correction_distance_ft": 6.0,
            "ball_speed_correction_ball_above_radar_ft": -0.33,
            "withhold_unresolved_track_speed": True,
            "shot_enrichment_task": None,
            "get_session_logger": lambda: None,
            "get_profile_store": lambda: SimpleNamespace(get_active=lambda: profile),
            "_publish_phone_shot": lambda *_a, **_k: None,
        }
        for name, value in values.items():
            self._swap(server, name, value)
        self._swap(server.socketio, "emit", self.recorder.emit)
        self._swap(server.socketio, "start_background_task", self._defer)
        return self

    def __exit__(self, *exc) -> None:
        self.deliver_enrichment()
        self._stack.close()

    def _swap(self, owner, name: str, value) -> None:
        original = getattr(owner, name)
        setattr(owner, name, value)
        self._stack.callback(setattr, owner, name, original)

    def _defer(self, target, *args, **kwargs):
        self._deferred.append(lambda: target(*args, **kwargs))
        return object()

    # -- driving the pipeline --------------------------------------------

    def _stamp(self, shot: Shot) -> Shot:
        """Give the shot a fixed place in time so fixtures are reproducible."""
        self._shots += 1
        shot.timestamp = BASE_TIME + timedelta(seconds=10 * self._shots)
        shot.impact_timestamp = BASE_EPOCH + 10 * self._shots
        return shot

    def publish(self, shot: Shot) -> None:
        """The real shot callback: provisional event now, enrichment deferred."""
        self.monitor.shots.append(shot)
        server.on_shot_detected(shot)

    def deliver_enrichment(self, *, after_ms: int = 0) -> None:
        """Run the deferred angle-radar work and wait for the real finalizer."""
        self.recorder.clock_ms += after_ms
        while self._deferred:
            self._deferred.pop(0)()
        with server._shot_finalization_condition:  # pylint: disable=protected-access
            idle = server._shot_finalization_condition.wait_for(  # pylint: disable=protected-access
                lambda: (
                    not server._shot_finalization_order  # pylint: disable=protected-access
                    and not server._shot_finalization_running  # pylint: disable=protected-access
                ),
                timeout=30.0,
            )
        if not idle:
            raise RuntimeError("the shot finalizer did not finish")

    def injected_shot(self, *, ball_mph: float = 100.04321987, club_mph: float = 80.0) -> Shot:
        """Level 2: a shot as the OPS processing would have produced it."""
        return self._stamp(
            Shot(
                ball_speed_mph=ball_mph,
                club_speed_mph=club_mph,
                timestamp=BASE_TIME,
                club=ClubType.IRON_9,
            )
        )

    def raw_ops_shot(self, capture, *, club: ClubType = ClubType.IRON_7) -> Shot | None:
        """Level 1: real OPS processing and real shot creation from an I/Q buffer."""
        ops = self._ops
        if not hasattr(ops, "processor"):
            # Only the processing half of the monitor: no radar, no trigger, no thread.
            from openflight.rolling_buffer.processor import RollingBufferProcessor

            ops.processor = RollingBufferProcessor()
            ops._shots = []  # pylint: disable=protected-access
            ops._shot_sequence_number = 0  # pylint: disable=protected-access
            ops.trigger_type = "sound"
        ops._current_club = club  # pylint: disable=protected-access
        processed = ops.processor.process_capture(capture, club_type=club)
        if processed is None:
            return None
        shot = ops._create_shot(processed)  # pylint: disable=protected-access
        if shot is None:
            return None
        shot.club = club
        return self._stamp(shot)

    def inject_runtime(self, result_or_error) -> None:
        """Level 2: replace the angle radar's answer with a prepared one."""
        if isinstance(result_or_error, Exception):

            def process_shot(**_kwargs):
                raise result_or_error

        else:

            def process_shot(**_kwargs):
                return result_or_error

        server.iwr6843_runtime = SimpleNamespace(process_shot=process_shot)

    def capture(self, **fields) -> SimpleNamespace:
        """Level 2: an angle-radar capture record to go with an injected result."""
        ts = BASE_EPOCH + 10 * (self._shots + 1)
        base = {
            "trigger_timestamp": ts + 0.01,
            "path": Path("scenario.l3dump"),
            "raw": b"raw",
            "dump_duration_s": 4.5,
            "error": None,
            "valid": True,
            "sequence": 1,
        }
        return SimpleNamespace(**{**base, **fields})


# -- scenarios ------------------------------------------------------------


def _raw(name, description, *, ball_ms, launch_deg, ops_ball_mph=None, snapshot=True, **dump):  # pylint: disable=too-many-arguments
    def run(player: Player) -> None:
        truth_mph = ball_ms * synth.MPS_TO_MPH
        ops_mph = truth_mph if ops_ball_mph is None else ops_ball_mph
        capture = synth.ops_capture(
            ball_mph=ops_mph, club_mph=ops_mph / 1.33, seed=11, host_timestamp=BASE_EPOCH
        )
        raw = synth.iwr_raw_dump(speed_ms=ball_ms, launch_deg=launch_deg, seed=7, **dump)
        player.source.raw = synth.iwr_snapshot_dump(raw) if snapshot else raw
        shot = player.raw_ops_shot(capture)
        if shot is None:
            player.recorder.note("ops_processing_returned_no_shot")
            return
        player.publish(shot)
        player.deliver_enrichment(after_ms=4500)

    return Scenario(name, 1, description, run)


def _injected(name, description, make_result, *, after_ms=4500):
    def run(player: Player) -> None:
        shot = player.injected_shot()
        result = make_result(player)
        player.inject_runtime(result)
        player.publish(shot)
        player.deliver_enrichment(after_ms=after_ms)

    return Scenario(name, 2, description, run)


def _result(player: Player, measurement, **capture) -> SimpleNamespace:
    return SimpleNamespace(
        capture=player.capture(**capture), measurement=measurement, club_path=None
    )


@dataclass(frozen=True)
class Scenario:
    """One named, levelled script for the player."""

    name: str
    level: int
    description: str
    run: Callable[[Player], None]


def _ops_noise(player: Player) -> None:
    capture = synth.ops_noise_capture(seed=3, host_timestamp=BASE_EPOCH)
    if player.raw_ops_shot(capture) is None:
        player.recorder.note("accepted_trigger_produced_no_shot_and_no_public_event")


def _truncated_dump(player: Player) -> None:
    capture = synth.ops_capture(ball_mph=100.7, club_mph=75.7, seed=11, host_timestamp=BASE_EPOCH)
    raw = synth.iwr_snapshot_dump(synth.iwr_raw_dump(speed_ms=45.0, launch_deg=18.0, seed=7))
    player.source.raw = raw[: len(raw) // 2]
    shot = player.raw_ops_shot(capture)
    player.publish(shot)
    player.deliver_enrichment(after_ms=4500)


def _queue_full(player: Player) -> None:
    """Fill the real enrichment queue so the real skip path fires."""
    player.inject_runtime(_result(player, _measurement("accepted", TWO_CHANNELS)))
    for _ in range(server._SHOT_ENRICHMENT_QUEUE_CAPACITY + 2):  # pylint: disable=protected-access
        player.recorder.clock_ms += 800
        player.publish(player.injected_shot())
    player.deliver_enrichment(after_ms=4500)


SCENARIOS: list[Scenario] = [
    _raw(
        "raw_normal_iron",
        "Clean 45 m/s ball at 18 degrees; both radars agree",
        ball_ms=45.0,
        launch_deg=18.0,
    ),
    _raw("raw_normal_fast", "Clean 60 m/s ball at 12 degrees", ball_ms=60.0, launch_deg=12.0),
    _raw(
        "raw_floor_reflection",
        "As raw_normal_iron with a floor reflection at 0.6 of the direct signal",
        ball_ms=45.0,
        launch_deg=18.0,
        image_gain=0.6,
    ),
    _raw(
        "raw_speed_dispute_adc_dump",
        "Speed radar reads 130 mph, angle radar sees a 100.7 mph target; raw ADC dump, so recovery cannot run",
        ball_ms=45.0,
        launch_deg=18.0,
        ops_ball_mph=130.0,
        snapshot=False,
    ),
    _raw(
        "raw_speed_dispute_snapshot_dump",
        "Same disagreement on the shipping dump format, where the real recovery search runs",
        ball_ms=45.0,
        launch_deg=18.0,
        ops_ball_mph=130.0,
    ),
    Scenario(
        "raw_ops_noise_only", 1, "Accepted trigger, speed-radar buffer holds only noise", _ops_noise
    ),
    Scenario(
        "raw_truncated_angle_dump",
        1,
        "Angle-radar dump cut in half before processing",
        _truncated_dump,
    ),
    _injected(
        "injected_two_channels",
        "Accepted, two agreeing channels",
        lambda p: _result(p, _measurement("accepted", TWO_CHANNELS)),
    ),
    _injected(
        "injected_single_channel",
        "Accepted on the first pass with only one channel measured",
        lambda p: _result(p, _measurement("accepted", ONE_CHANNEL)),
    ),
    _injected(
        "injected_speed_dispute",
        "Unresolved speed disagreement",
        lambda p: _result(
            p, _measurement("accepted_track_speed_warning", TWO_CHANNELS, track_speed_mph=131.0)
        ),
    ),
    _injected(
        "injected_impact_time_recovery",
        "Accepted through the low-confidence impact-time recovery",
        lambda p: _result(p, _measurement("accepted_low_confidence_recovery", TWO_CHANNELS)),
    ),
    _injected(
        "injected_rejected",
        "Angle radar rejected its own track",
        lambda p: _result(p, LCMFResult(status="rejected_track_quality", track_speed_mph=88.0)),
    ),
    _injected(
        "injected_no_capture",
        "No angle-radar capture matched the impact",
        lambda p: SimpleNamespace(capture=None, measurement=None, club_path=None),
    ),
    _injected(
        "injected_invalid_capture",
        "Angle-radar dump arrived short",
        lambda p: _result(p, None, valid=False, error="short dump"),
    ),
    _injected(
        "injected_processing_failed",
        "Angle-radar processing raised",
        lambda p: RuntimeError("dump decode failed"),
    ),
    _injected(
        "injected_delayed_result",
        "As injected_two_channels, with the final result 15 seconds after the provisional one",
        lambda p: _result(p, _measurement("accepted", TWO_CHANNELS)),
        after_ms=15000,
    ),
    Scenario(
        "injected_enrichment_queue_full",
        2,
        "More shots than the enrichment queue holds; the real skip path fires",
        _queue_full,
    ),
]


def run_scenario(scenario: Scenario) -> list[dict]:
    """Play one level 1 or 2 scenario and return its transport records."""
    with Player() as player:
        scenario.run(player)
        records = player.recorder.records
    for record in records:
        record["level"] = scenario.level
        record["delivered"] = True
    return records


# -- level 3: replayed events with transport faults -----------------------


def _events(records: list[dict]) -> list[dict]:
    return [r for r in records if r["kind"] == "event"]


def _renumber(records: list[dict]) -> list[dict]:
    return [{**r, "seq": i + 1, "level": 3} for i, r in enumerate(records)]


def replay_duplicate(source: list[dict]) -> list[dict]:
    """Every event delivered twice, as an at-least-once transport may."""
    out = []
    for record in _events(source):
        out += [record, {**record, "at_ms": record["at_ms"] + 40}]
    return _renumber(out)


def replay_out_of_order(source: list[dict]) -> list[dict]:
    """The final result delivered before the provisional one."""
    return _renumber(list(reversed(_events(source))))


def replay_disconnect(source: list[dict]) -> list[dict]:
    """Client drops after the provisional event and reconnects after the final one.

    The final event is marked undelivered. What a reconnecting client receives
    is the server's own ``session_state``, recorded by level 2.
    """
    events = _events(source)
    shots = [r for r in events if r["event"] != "session_state"]
    state = [r for r in events if r["event"] == "session_state"]
    first, rest = shots[0], shots[1:]
    last_ms = rest[-1]["at_ms"] if rest else first["at_ms"]
    out = [first, {"at_ms": first["at_ms"] + 200, "kind": "transport", "action": "disconnect"}]
    out += [{**r, "delivered": False} for r in rest]
    out.append({"at_ms": last_ms + 3000, "kind": "transport", "action": "reconnect"})
    out += [{**r, "at_ms": last_ms + 3050} for r in state]
    return _renumber([{"delivered": True, **r} for r in out])


def run_with_session_state(scenario: Scenario) -> list[dict]:
    """Play a scenario, then record the server's real reconnect payload."""
    with Player() as player:
        scenario.run(player)
        server.socketio.emit("session_state", server._session_state_payload())  # pylint: disable=protected-access
        records = player.recorder.records
    for record in records:
        record["level"] = scenario.level
        record["delivered"] = True
    return records


REPLAYS: dict[str, tuple[str, str, Callable[[list[dict]], list[dict]]]] = {
    "replayed_duplicate_delivery": (
        "injected_two_channels",
        "Each recorded event delivered twice",
        replay_duplicate,
    ),
    "replayed_out_of_order": (
        "injected_two_channels",
        "Final event delivered before the provisional event",
        replay_out_of_order,
    ),
    "replayed_disconnect_before_final": (
        "injected_two_channels",
        "Client misses the final event and reconnects to the server's session_state",
        replay_disconnect,
    ),
}


def build_all() -> dict[str, list[dict]]:
    """Every fixture, keyed by scenario name."""
    by_name = {s.name: s for s in SCENARIOS}
    out = {s.name: run_scenario(s) for s in SCENARIOS}
    for name, (source, _description, transform) in REPLAYS.items():
        scenario = by_name[source]
        records = run_with_session_state(scenario) if name.endswith("before_final") else out[source]
        out[name] = transform(json.loads(json.dumps(records)))
    return out


def manifest() -> dict:
    """What each fixture is and what it does not exercise."""
    entries = [
        {"name": s.name, "level": s.level, "kind": LEVELS[s.level], "description": s.description}
        for s in SCENARIOS
    ]
    entries += [
        {"name": name, "level": 3, "kind": LEVELS[3], "description": d, "replays": source}
        for name, (source, d, _t) in REPLAYS.items()
    ]
    return {
        "player_version": PLAYER_VERSION,
        "origin": "synthetic",
        "warning": "Synthetic. Not evidence of accuracy. Never mix with physical captures.",
        "bypassed": {LEVELS[level]: stages for level, stages in BYPASSED.items()},
        "scenarios": entries,
    }


def write_all(directory: Path) -> list[Path]:
    """Write one JSONL file per scenario and a manifest. Returns the files written."""
    directory.mkdir(parents=True, exist_ok=True)
    written = []
    for name, records in build_all().items():
        path = directory / f"{name}.jsonl"
        path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in records))
        written.append(path)
    path = directory / "manifest.json"
    path.write_text(json.dumps(manifest(), indent=1, sort_keys=True) + "\n")
    return written + [path]
