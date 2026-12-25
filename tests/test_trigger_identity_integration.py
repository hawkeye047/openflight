"""Trigger identity from the radar reply through every record the server writes.

Real sound trigger, monitor loop, server shot pipeline (enrichment queue and
ordered finalization included) and JSONL. The serial port, signal processing,
angle radar runtime and camera runtime are faked. Software verification only.
"""

import time
from datetime import datetime

import pytest

import openflight.server as server_module
from openflight.launch_monitor import Shot
from tests.test_ops243_settings_evidence import BUFFER_TYPES, Rig, _Loose


class FakeAngleRadar:
    """Angle radar runtime: scripted match or no match per shot."""

    def __init__(self, matches):
        self._matches = list(matches)
        self.calls = []

    def process_shot(self, **kwargs):
        self.calls.append(kwargs["ball_speed_mph"])
        matched = self._matches.pop(0)
        capture = (
            _Loose(trigger_timestamp=kwargs["impact_timestamp"], raw=b"dump", dump_duration_s=0.1)
            if matched
            else None
        )
        return _Loose(capture=capture, measurement=None, club_path=None)


class FakeCamera:
    """Camera runtime: scripted clip or no clip per shot."""

    def __init__(self, matches):
        self._matches = list(matches)
        self.sequence = 0

    def capture_for_shot(self, impact_timestamp, timeout_s=2.0):
        if not self._matches.pop(0):
            return None
        self.sequence += 1
        return _Loose(
            trigger_timestamp=impact_timestamp,
            path=None,
            metadata={},
            error=None,
            valid=False,
            sequence=self.sequence,
        )

    camera_analysis_eligible = False

    @staticmethod
    def status():
        return {}


@pytest.fixture(name="pipeline")
def _pipeline(tmp_path, monkeypatch):
    rig = Rig(tmp_path, monkeypatch)
    rig.monitor._create_shot = lambda processed: Shot(
        ball_speed_mph=processed.ball_speed_mph,
        timestamp=datetime.now(),
        impact_timestamp=1000.0 + rig.count,
        mode="rolling-buffer",
    )
    real_process = rig.monitor.processor.process_capture

    def process_capture(*args, **kwargs):
        processed = real_process(*args, **kwargs)
        if processed is not None:
            processed.ball_speed_mph = 140.0 + rig.count  # distinct per shot
        return processed

    monkeypatch.setattr(rig.monitor.processor, "process_capture", process_capture)
    rig.monitor._shot_callback = server_module.on_shot_detected
    return rig


def _wait_for_shots(rig, expected, timeout_s=15.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        text = rig.logger.session_path.read_text()
        if text.count('"type": "shot_detected"') >= expected:
            return
        time.sleep(0.02)
    raise AssertionError(f"only saw {text.count('shot_detected')} of {expected} shots")


def _by_trigger(entries):
    grouped = {}
    for entry in entries:
        if entry.get("trigger_id") is not None:
            grouped.setdefault(entry["trigger_id"], []).append(entry)
    return grouped


def test_consecutive_shots_keep_their_own_identity_on_every_record(pipeline, monkeypatch):
    angle = FakeAngleRadar([True, False, True])
    camera = FakeCamera([True, False, True])
    monkeypatch.setattr(server_module, "iwr6843_runtime", angle)
    monkeypatch.setattr(server_module, "camera_capture_runtime", camera)
    pipeline.startup()

    # accepted, rejected, accepted, failed, accepted: five triggers, three shots
    pipeline.capture("accepted", "rejected", "accepted", "failed", "accepted")
    _wait_for_shots(pipeline, 3)

    entries = pipeline.entries()
    uuid_ = entries[0]["session_uuid"]
    grouped = _by_trigger(entries)
    assert sorted(grouped) == [1, 2, 3, 4, 5]
    assert all(e["session_uuid"] == uuid_ for records in grouped.values() for e in records)

    def kinds(trigger_id):
        return sorted(e["type"] for e in grouped[trigger_id])

    shot_records = [
        "camera_capture",
        "iwr6843_capture",
        "rolling_buffer_capture",
        "shot_detected",
        "trigger_event",
    ]
    assert kinds(1) == kinds(3) == kinds(5) == shot_records
    assert kinds(2) == ["rejected_capture", "trigger_event"]
    assert kinds(4) == ["failed_capture", "trigger_event"]

    for trigger_id in (1, 3, 5):
        records = {e["type"]: e for e in grouped[trigger_id]}
        speed = records["rolling_buffer_capture"]["ball_speed_mph"]
        # The same swing on every record: speed, shot number and impact time agree.
        shot_entry = records["shot_detected"]
        # The server may apply its cosine correction to the reported speed;
        # the radial speed the radar measured is then kept as the raw value.
        measured = shot_entry.get("ball_speed_raw_mph") or shot_entry["ball_speed_mph"]
        assert measured == speed
        assert records["iwr6843_capture"]["ball_speed_mph"] == speed
        number = records["shot_detected"]["shot_number"]
        assert records["iwr6843_capture"]["shot_number"] == number
        assert records["camera_capture"]["shot_number"] == number
        impact = records["iwr6843_capture"]["shot_timestamp"]
        assert records["camera_capture"]["shot_timestamp"] == impact
        assert records["trigger_event"]["accepted"] is True
    speeds = [
        next(e for e in grouped[i] if e["type"] == "rolling_buffer_capture")["ball_speed_mph"]
        for i in (1, 3, 5)
    ]
    assert len(set(speeds)) == 3  # three different swings, not one repeated

    # Trigger 3 had no angle capture and no camera clip. Both are still recorded
    # against trigger 3, as misses, and do not borrow a neighbour's ID.
    missed = {e["type"]: e for e in grouped[3]}
    assert missed["camera_capture"]["capture_error"] == "no_matching_camera_capture"
    assert missed["camera_capture"]["trigger_timestamp"] is None
    assert missed["iwr6843_capture"]["capture_error"] == (
        "no capture matched the OPS impact timestamp"
    )
    for trigger_id in (1, 5):
        matched = {e["type"]: e for e in grouped[trigger_id]}
        assert matched["camera_capture"]["trigger_timestamp"] is not None
        assert matched["iwr6843_capture"]["capture_error"] is None

    # One event per trigger, at most one buffer per trigger.
    for trigger_id, records in grouped.items():
        assert sum(e["type"] == "trigger_event" for e in records) == 1
        assert sum(e["type"] in BUFFER_TYPES for e in records) == 1


def test_shot_without_optional_hardware_still_carries_its_trigger_id(pipeline, monkeypatch):
    monkeypatch.setattr(server_module, "iwr6843_runtime", None)
    monkeypatch.setattr(server_module, "camera_capture_runtime", None)
    pipeline.startup()

    pipeline.capture("failed", "accepted", "accepted")
    _wait_for_shots(pipeline, 2)

    grouped = _by_trigger(pipeline.entries())
    assert [e["type"] for e in grouped[1]] == ["failed_capture", "trigger_event"]
    for trigger_id in (2, 3):
        assert sorted(e["type"] for e in grouped[trigger_id]) == [
            "rolling_buffer_capture",
            "shot_detected",
            "trigger_event",
        ]
