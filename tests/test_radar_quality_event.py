"""The fork's additive radar-quality evidence on the serialized shot event.

Each case runs a constructed estimator result through the real
``_process_iwr6843_angle`` and ``_finalize_shot_detected`` and compares the
emitted ``shot`` event with a committed fixture in
``tests/fixtures/radar_quality``. Regenerate with::

    REGENERATE_RADAR_FIXTURES=1 PYTHONPATH=src pytest tests/test_radar_quality_event.py

Software verification only. Nothing here ran on a radar.
"""

import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

import openflight.server as server_module
from openflight.iwr6843.lcmf import (
    ANGLE_CORRECTION_DEG,
    LCMFResult,
    combine_channels,
    measured_channels,
)
from openflight.iwr6843_eligibility import radar_quality
from openflight.launch_monitor import ClubType, Shot

FIXTURES = Path(__file__).parent / "fixtures" / "radar_quality"
LEGACY_KEYS = (
    (Path(__file__).parent / "fixtures" / "radar_quality" / "legacy_shot_keys.txt")
    .read_text()
    .split()
)
NEW_KEYS = {"launch_angle_vertical_quality", "ball_speed_correction"}

AGREEING = ({"two8": 19.6, "four4_path_tdm": 20.5}, {"two8": 2.1, "four4_path_tdm": 1.4})
ONE_MEASURED = ({"two8": 19.6, "four4_path_tdm": 31.0}, {"two8": 2.1, "four4_path_tdm": None})
OUTLIER_DROPPED = ({"two8": 19.6, "four4_path_tdm": 31.0}, {"two8": 2.1, "four4_path_tdm": 0.3})
# Values a radar actually produces: nothing lands on a round number.
UNROUNDED = (
    {"two8": 19.6314159, "four4_path_tdm": 20.5127183},
    {"two8": 2.1, "four4_path_tdm": 1.4},
)
UNROUNDED_SPEED_MPH = 100.04321987


def lcmf(status, channels=AGREEING, track_speed_mph=101.0):
    """An estimator result assembled the way ``estimate_lcmf_v1`` assembles one."""
    components, evidence = channels
    raw, used, single = combine_channels(components, evidence)
    assert raw is not None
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


# name -> (measurement factory or marker, withhold flag)
CASES = {
    "accepted_two_channels": (lambda: lcmf("accepted"), True),
    "accepted_two_channels_unrounded": (
        lambda: lcmf("accepted", UNROUNDED, track_speed_mph=101.3377),
        True,
    ),
    "accepted_single_channel_one_measured": (lambda: lcmf("accepted", ONE_MEASURED), True),
    "accepted_single_channel_outlier_dropped": (lambda: lcmf("accepted", OUTLIER_DROPPED), True),
    "ops_guided_two_channels": (lambda: lcmf("accepted_ops_guided"), True),
    "ops_guided_single_channel": (
        lambda: lcmf("accepted_ops_guided_single_channel", ONE_MEASURED),
        True,
    ),
    "impact_time_recovery": (lambda: lcmf("accepted_low_confidence_recovery"), True),
    "speed_disagreement_withheld": (
        lambda: lcmf("accepted_track_speed_warning", track_speed_mph=131.0),
        True,
    ),
    "speed_disagreement_overridden": (
        lambda: lcmf("accepted_track_speed_warning", track_speed_mph=131.0),
        False,
    ),
    "unknown_status_withheld": (lambda: lcmf("accepted_something_new"), True),
    "unknown_status_withheld_despite_override": (lambda: lcmf("accepted_something_new"), False),
    "rejected": (lambda: LCMFResult(status="rejected_track_quality", track_speed_mph=88.0), True),
    "no_measurement": (lambda: None, True),
    "no_capture": ("no_capture", True),
    "invalid_capture": ("invalid_capture", True),
    "processing_failed": ("raises", True),
    "angle_radar_not_configured": ("not_configured", True),
    "legacy_result_without_status": (
        lambda: SimpleNamespace(
            accepted=True,
            angle_deg=18.5,
            n_snapshots=18,
            n_frames=5,
            component_std_deg=1.4,
            to_dict=lambda: {"estimator": "lcmf_v1", "launch_angle_deg": 18.5},
        ),
        True,
    ),
}


@pytest.fixture(name="run")
def _run(monkeypatch):
    server_module._reset_shot_sequence()
    for name, value in {
        "monitor": None,
        "kld7_vertical": None,
        "kld7_horizontal": None,
        "camera_capture_runtime": None,
        "debug_mode": False,
        "sim_connectors": [],
        "ballistics_enabled": True,
        "calculated_spin_enabled": False,
        "ball_speed_correction_enabled": True,
        "ball_speed_correction_distance_ft": 6.0,
        "ball_speed_correction_ball_above_radar_ft": -0.33,
        "camera_capture_config": {"enabled": False},
    }.items():
        monkeypatch.setattr(server_module, name, value)
    monkeypatch.setattr(server_module, "get_session_logger", lambda: None)

    def run(name, *, correction=True):
        what, withhold = CASES[name]
        emitted = []
        monkeypatch.setattr(
            server_module.socketio,
            "emit",
            lambda event, payload=None, **_k: emitted.append((event, payload)),
        )
        monkeypatch.setattr(server_module, "withhold_unresolved_track_speed", withhold)
        monkeypatch.setattr(server_module, "ball_speed_correction_enabled", correction)
        capture = SimpleNamespace(
            trigger_timestamp=100.01,
            path=Path("/tmp/test.l3dump"),
            raw=b"raw",
            dump_duration_s=4.5,
            error=None,
            valid=True,
            sequence=1,
        )
        if what == "not_configured":
            runtime = None
        elif what == "raises":

            def boom(**_kwargs):
                raise RuntimeError("dump decode failed")

            runtime = SimpleNamespace(process_shot=boom)
        elif what == "no_capture":
            runtime = SimpleNamespace(
                process_shot=lambda **_k: SimpleNamespace(
                    capture=None, measurement=None, club_path=None
                )
            )
        elif what == "invalid_capture":
            capture.valid = False
            capture.error = "short dump"
            runtime = SimpleNamespace(
                process_shot=lambda **_k: SimpleNamespace(
                    capture=capture, measurement=None, club_path=None
                )
            )
        else:
            measurement = what()
            runtime = SimpleNamespace(
                process_shot=lambda **_k: SimpleNamespace(
                    capture=capture, measurement=measurement, club_path=None
                )
            )
        monkeypatch.setattr(server_module, "iwr6843_runtime", runtime)
        shot = Shot(
            ball_speed_mph=UNROUNDED_SPEED_MPH if name.endswith("_unrounded") else 100.0,
            club_speed_mph=80.0,
            timestamp=datetime(2026, 12, 25, 12, 0, 0),
            impact_timestamp=100.0,
            club=ClubType.IRON_9,
        )
        server_module._process_iwr6843_angle(shot)
        server_module._finalize_shot_detected(shot, emit_event="shot")
        events = [p for e, p in emitted if e == "shot"]
        assert len(events) == 1
        status = [p["iwr6843"] for e, p in emitted if e == "trigger_diagnostic_update"]
        return {"shot": events[0]["shot"], "trigger_status": status[0] if status else None}

    return run


@pytest.mark.parametrize("name", sorted(CASES))
def test_serialized_event_matches_the_committed_fixture(run, name):
    produced = json.loads(json.dumps(run(name)))  # what a consumer actually receives
    path = FIXTURES / f"{name}.json"
    if os.environ.get("REGENERATE_RADAR_FIXTURES"):
        path.write_text(json.dumps(produced, indent=1, sort_keys=True) + "\n")
    assert produced == json.loads(path.read_text())


@pytest.mark.parametrize("name", sorted(CASES))
def test_existing_event_keys_are_all_still_present_and_only_two_are_added(run, name):
    shot = run(name)["shot"]
    legacy = set(LEGACY_KEYS) - {
        "mode",
        "readings",
        "readings_count",
    }  # dropped by shot_to_dict before this change too
    assert legacy <= set(shot)
    assert set(shot) - legacy == NEW_KEYS


def _quality(run, name):
    return run(name)["shot"]["launch_angle_vertical_quality"]


class TestChannelEvidence:
    def test_accepted_status_does_not_imply_two_channels(self, run):
        two = run("accepted_two_channels")["shot"]
        one = run("accepted_single_channel_one_measured")["shot"]
        dropped = run("accepted_single_channel_outlier_dropped")["shot"]
        for shot in (two, one, dropped):
            assert shot["launch_angle_vertical_source"] == "radar"
            assert shot["launch_angle_vertical_quality"]["status"] == "accepted"
            assert shot["launch_angle_vertical_quality"]["recovery"] == "none"
        assert two["launch_angle_vertical_quality"]["channel_support"] == "multiple"
        assert two["launch_angle_vertical_quality"]["channels_used"] == ["two8", "four4_path_tdm"]
        for shot in (one, dropped):
            quality = shot["launch_angle_vertical_quality"]
            assert quality["channel_support"] == "single"
            assert quality["single_channel"] is True
            assert quality["channels_used"] == ["two8"]
            assert (
                shot["launch_angle_vertical_confidence"] < two["launch_angle_vertical_confidence"]
            )

    def test_a_single_channel_baseline_is_not_reported_as_a_recovery(self, run):
        assert _quality(run, "accepted_single_channel_one_measured")["recovery"] == "none"
        assert _quality(run, "ops_guided_single_channel")["recovery"] == "ops_guided"
        assert _quality(run, "ops_guided_single_channel")["channel_support"] == "single"
        assert _quality(run, "ops_guided_two_channels")["channel_support"] == "multiple"
        assert _quality(run, "impact_time_recovery")["recovery"] == "impact_time"

    @pytest.mark.parametrize(
        ("single", "channels", "expected"),
        [
            (True, ["a"], "single"),
            (False, ["a", "b"], "multiple"),
            (False, ["a"], "conflicting"),
            (True, ["a", "b"], "conflicting"),
            (False, [], "conflicting"),
            (True, [], "conflicting"),
            (None, ["a", "b"], "unknown"),
            ("no", ["a", "b"], "unknown"),
            (False, None, "unknown"),
            (False, ["two8", "two8 "], "conflicting"),  # padded copy of one name
            (False, ["two8", " two8"], "conflicting"),
            (False, ["two8", "four4\t"], "conflicting"),  # padding alone is malformed
            (True, ["two8 "], "conflicting"),
            (False, ["a", "a"], "conflicting"),  # one name twice is not two channels
            (False, ["a", ""], "conflicting"),
            (False, ["a", "  "], "conflicting"),
            (False, ["a", None], "conflicting"),
            (False, ["a", 2], "conflicting"),
            (True, [""], "conflicting"),
            (False, ("a", "b"), "multiple"),
            (False, "ab", "unknown"),  # a bare string is not a list of channels
        ],
    )
    def test_absent_or_inconsistent_evidence_is_never_read_as_corroboration(
        self, single, channels, expected
    ):
        result = SimpleNamespace(
            status="accepted", angle_deg=20.0, single_channel=single, channels_used=channels
        )
        assert radar_quality(result, outcome="used")["channel_support"] == expected

    def test_missing_measurement_reports_unknown_everything(self):
        quality = radar_quality(None, outcome="no_measurement", reason="no LCMF measurement")
        assert quality["status"] is None and quality["angle_deg"] is None
        assert quality["channel_support"] == "unknown" and quality["recovery"] is None


class TestOutcomes:
    def test_disputed_angle_is_kept_as_evidence_and_not_used(self, run):
        shot = run("speed_disagreement_withheld")["shot"]
        quality = shot["launch_angle_vertical_quality"]
        assert quality["outcome"] == "withheld"
        assert quality["reason"] == "track_speed_disagreement_unresolved"
        assert quality["status"] == "accepted_track_speed_warning"
        assert quality["recovery"] == "unresolved"
        assert quality["angle_deg"] == pytest.approx(20.05 + ANGLE_CORRECTION_DEG)
        assert quality["track_speed_mph"] == 131.0 and quality["ops_ball_speed_mph"] == 100.0
        assert shot["launch_angle_vertical_source"] == "estimated"
        assert shot["launch_angle_vertical"] != pytest.approx(quality["angle_deg"])

    def test_override_exempts_only_the_named_warning(self, run):
        allowed = run("speed_disagreement_overridden")["shot"]
        assert allowed["launch_angle_vertical_source"] == "radar"
        assert allowed["launch_angle_vertical_quality"]["outcome"] == "used"
        assert allowed["launch_angle_vertical_quality"]["speed_warning_overridden"] is True
        assert allowed["launch_angle_vertical_quality"]["status"] == "accepted_track_speed_warning"

        for name in ("unknown_status_withheld", "unknown_status_withheld_despite_override"):
            shot = run(name)["shot"]
            quality = shot["launch_angle_vertical_quality"]
            assert shot["launch_angle_vertical_source"] == "estimated", name
            assert quality["outcome"] == "withheld"
            assert quality["reason"] == "unrecognised_accepted_status:accepted_something_new"
            assert quality["recovery"] is None
            assert quality["speed_warning_overridden"] is False

    @pytest.mark.parametrize(
        ("status", "withhold", "used"),
        [
            ("accepted", True, True),
            ("accepted", False, True),
            ("accepted_ops_guided", True, True),
            ("accepted_ops_guided", False, True),
            ("accepted_ops_guided_single_channel", True, True),
            ("accepted_ops_guided_single_channel", False, True),
            ("accepted_low_confidence_recovery", True, True),
            ("accepted_low_confidence_recovery", False, True),
            ("accepted_track_speed_warning", True, False),
            ("accepted_track_speed_warning", False, True),
            ("accepted_something_new", True, False),
            ("accepted_something_new", False, False),
            ("accepted_track_speed_warning_v2", False, False),
            ("accepted_", False, False),
        ],
    )
    def test_override_matrix(self, run, monkeypatch, status, withhold, used):
        monkeypatch.setitem(CASES, "matrix", (lambda: lcmf(status), withhold))
        shot = run("matrix")["shot"]
        assert (shot["launch_angle_vertical_source"] == "radar") is used
        assert shot["launch_angle_vertical_quality"]["outcome"] == ("used" if used else "withheld")
        assert shot["launch_angle_vertical_quality"]["status"] == status

    def test_missing_evidence_rejection_and_failure_are_distinguished(self, run):
        outcomes = {
            name: _quality(run, name)["outcome"]
            for name in (
                "rejected",
                "no_measurement",
                "no_capture",
                "invalid_capture",
                "processing_failed",
            )
        }
        assert outcomes == {
            "rejected": "rejected",
            "no_measurement": "no_measurement",
            "no_capture": "no_capture",
            "invalid_capture": "invalid_capture",
            "processing_failed": "processing_failed",
        }
        assert _quality(run, "rejected")["reason"] == "rejected_track_quality"
        assert _quality(run, "invalid_capture")["reason"] == "short dump"
        assert _quality(run, "processing_failed")["reason"] == "RuntimeError"
        assert run("angle_radar_not_configured")["shot"]["launch_angle_vertical_quality"] is None

    def test_legacy_result_without_a_status_is_used_but_claims_nothing(self, run):
        shot = run("legacy_result_without_status")["shot"]
        quality = shot["launch_angle_vertical_quality"]
        assert shot["launch_angle_vertical_source"] == "radar"
        assert quality["outcome"] == "used"
        assert quality["status"] is None
        assert quality["channel_support"] == "unknown"
        assert quality["recovery"] is None


class TestSpeedCorrectionProvenance:
    def test_raw_speed_and_the_angle_used_are_always_identifiable(self, run):
        for name in CASES:
            shot = run(name)["shot"]
            correction = shot["ball_speed_correction"]
            expected_raw = 100.0  # 100.04321987 rounds to the same display value
            assert shot["ball_speed_raw_mph"] == expected_raw, name
            assert correction["applied"] is True
            # one reading, one representation: an exact match, on every outcome
            assert correction["radial_mph"] == shot["ball_speed_raw_mph"] == expected_raw, name
            assert correction["launch_angle_deg"] == shot["launch_angle_vertical"]
            assert correction["launch_angle_source"] == shot["launch_angle_vertical_source"]
            assert (correction["ball_distance_ft"], correction["ball_above_radar_ft"]) == (
                6.0,
                -0.33,
            )

    def test_a_withheld_angle_is_never_the_one_that_corrected_the_speed(self, run):
        for name in (
            "speed_disagreement_withheld",
            "unknown_status_withheld",
            "rejected",
            "no_capture",
        ):
            shot = run(name)["shot"]
            assert shot["ball_speed_correction"]["launch_angle_source"] == "estimated", name
            withheld_angle = shot["launch_angle_vertical_quality"]["angle_deg"]
            if withheld_angle is not None:
                assert shot["ball_speed_correction"]["launch_angle_deg"] != pytest.approx(
                    withheld_angle
                )

    def test_correction_disabled_is_stated(self, run):
        shot = run("accepted_two_channels", correction=False)["shot"]
        assert shot["ball_speed_correction"] == {"applied": False, "reason": "disabled"}
        assert (
            shot["ball_speed_raw_mph"] is None
        )  # unchanged upstream behaviour: raw is only set when corrected
        assert shot["ball_speed_mph"] == 100.0


class TestCompatibility:
    def test_a_shot_that_never_met_the_angle_radar_serializes_as_before_plus_two_nulls(self):
        shot = Shot(ball_speed_mph=100.0, timestamp=datetime(2026, 12, 25, 12, 0, 0))
        data = shot.to_dict()
        assert list(data)[: len(LEGACY_KEYS)] == LEGACY_KEYS  # same keys, same order
        assert list(data)[len(LEGACY_KEYS) :] == [
            "launch_angle_vertical_quality",
            "ball_speed_correction",
        ]
        assert (
            data["launch_angle_vertical_quality"] is None and data["ball_speed_correction"] is None
        )

    def test_event_evidence_is_a_copy(self, run):
        shot = Shot(ball_speed_mph=100.0, timestamp=datetime(2026, 12, 25, 12, 0, 0))
        shot.launch_angle_vertical_quality = radar_quality(None, outcome="no_capture")
        shot.to_dict()["launch_angle_vertical_quality"]["outcome"] = "used"
        assert shot.launch_angle_vertical_quality["outcome"] == "no_capture"

    def test_existing_values_are_unchanged_for_a_clean_two_channel_result(self, run):
        shot = run("accepted_two_channels")["shot"]
        assert shot["launch_angle_vertical"] == pytest.approx(20.05 + ANGLE_CORRECTION_DEG)
        assert shot["launch_angle_vertical_source"] == "radar"
        assert shot["angle_source"] == "radar"
        assert shot["ball_speed_raw_mph"] == 100.0
        assert shot["carry_spin_adjusted"] is not None


class TestOneReadingOneRepresentation:
    """A consumer that compares the event's two radial speeds exactly must not be misled."""

    def test_unrounded_inputs_still_give_one_consistent_event(self, run):
        shot = run("accepted_two_channels_unrounded")["shot"]
        correction = shot["ball_speed_correction"]
        quality = shot["launch_angle_vertical_quality"]
        assert shot["ball_speed_raw_mph"] == 100.0
        assert correction["radial_mph"] == shot["ball_speed_raw_mph"]
        # the launch angle is one unrounded float in all three places
        assert (
            shot["launch_angle_vertical"] == quality["angle_deg"] == correction["launch_angle_deg"]
        )
        assert shot["launch_angle_vertical"] != round(shot["launch_angle_vertical"], 2)
        # the evidence of what the runtime compared keeps full precision
        assert quality["ops_ball_speed_mph"] == UNROUNDED_SPEED_MPH
        assert shot["launch_angle_vertical_source"] == "radar"
        assert quality["channel_support"] == "multiple"

    def test_rounding_the_event_does_not_alter_the_shot_object(self, run, monkeypatch):
        from datetime import datetime as _dt

        shot = Shot(ball_speed_mph=103.1, timestamp=_dt(2026, 12, 25, 12, 0, 0))
        shot.ball_speed_correction = {"applied": True, "radial_mph": UNROUNDED_SPEED_MPH}
        assert server_module.shot_to_dict(shot)["ball_speed_correction"]["radial_mph"] == 100.0
        assert shot.ball_speed_correction["radial_mph"] == UNROUNDED_SPEED_MPH

    def test_no_correction_record_is_left_alone(self):
        shot = Shot(ball_speed_mph=100.0, timestamp=datetime(2026, 12, 25, 12, 0, 0))
        assert server_module.shot_to_dict(shot)["ball_speed_correction"] is None
        shot.ball_speed_correction = {"applied": False, "reason": "disabled"}
        assert server_module.shot_to_dict(shot)["ball_speed_correction"] == {
            "applied": False,
            "reason": "disabled",
        }
