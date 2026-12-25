"""An unresolved OPS/TI speed disagreement must not reach the shot as a radar angle.

Software verification only: the estimator result, capture and runtime are
constructed or faked. Nothing here ran on a radar.
"""

from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import openflight.iwr6843.runtime as runtime_module
import openflight.server as server_module
from openflight.iwr6843.lcmf import SINGLE_CHANNEL_CONFIDENCE_FACTOR, LCMFResult
from openflight.iwr6843_eligibility import (
    UNRESOLVED_TRACK_SPEED_REASON,
    launch_angle_withheld_reason,
)
from openflight.launch_monitor import ClubType, Shot
from openflight.speed_correction import correct_ball_speed

TRUE_ANGLE = 20.0
GHOST_ANGLE = 36.0  # a false track of the size upstream's driver table shows


def _result(status, angle=TRUE_ANGLE, **extra):
    return LCMFResult(
        status=status,
        angle_deg=angle,
        n_snapshots=18,
        n_frames=5,
        component_std_deg=1.0,
        track_speed_mph=100.0,
        **extra,
    )


@pytest.fixture(name="harness")
def _harness(monkeypatch):
    emitted = []
    logged = []

    class Logger:
        stats = {}

        @staticmethod
        def log_iwr6843_capture(**kwargs):
            logged.append(kwargs)

        @staticmethod
        def log_shot(**_kwargs):
            return None

    def install(measurement, club_path=None):
        capture = SimpleNamespace(
            trigger_timestamp=100.01,
            path=Path("/tmp/test.l3dump"),
            raw=b"raw",
            dump_duration_s=4.5,
            error=None,
            valid=True,
            sequence=1,
        )
        runtime = SimpleNamespace(
            process_shot=lambda **_kwargs: SimpleNamespace(
                capture=capture, measurement=measurement, club_path=club_path
            )
        )
        monkeypatch.setattr(server_module, "iwr6843_runtime", runtime)

    monkeypatch.setattr(server_module, "get_session_logger", Logger)
    monkeypatch.setattr(
        server_module.socketio,
        "emit",
        lambda event, payload=None, **_k: emitted.append((event, payload)),
    )
    monkeypatch.setattr(server_module, "withhold_unresolved_track_speed", True)
    return SimpleNamespace(install=install, emitted=emitted, logged=logged)


def _shot():
    return Shot(
        ball_speed_mph=100.0,
        club_speed_mph=80.0,
        timestamp=datetime.now(),
        impact_timestamp=100.0,
        club=ClubType.IRON_9,
    )


def _iwr_status(harness):
    updates = [p["iwr6843"] for e, p in harness.emitted if e == "trigger_diagnostic_update"]
    assert len(updates) == 1
    return updates[0]


class TestGate:
    @pytest.mark.parametrize(
        "status",
        [
            "accepted",
            "accepted_ops_guided",
            "accepted_ops_guided_single_channel",
            "accepted_low_confidence_recovery",
        ],
    )
    def test_known_accepted_statuses_pass(self, status):
        assert launch_angle_withheld_reason(_result(status)) is None

    def test_unresolved_disagreement_is_withheld(self):
        assert (
            launch_angle_withheld_reason(_result("accepted_track_speed_warning"))
            == UNRESOLVED_TRACK_SPEED_REASON
        )

    @pytest.mark.parametrize(
        "status",
        [
            "accepted_track_speed_warning ",
            "accepted_track_speed_warning_v2",
            "accepted_",
            "accepted_something_new",
        ],
    )
    def test_unrecognised_accepted_status_is_withheld_not_trusted(self, status):
        measurement = _result(status)
        assert measurement.accepted  # the estimator's own predicate lets it through
        assert launch_angle_withheld_reason(measurement) == f"unrecognised_accepted_status:{status}"

    @pytest.mark.parametrize("status", ["rejected_track_quality", "no_impact", ""])
    def test_rejected_results_are_left_to_the_caller(self, status):
        measurement = _result(status)
        assert not measurement.accepted
        assert launch_angle_withheld_reason(measurement) is None

    def test_accepted_status_without_an_angle_is_not_accepted(self):
        measurement = _result("accepted_track_speed_warning", angle=None)
        assert not measurement.accepted
        assert launch_angle_withheld_reason(measurement) is None

    def test_result_without_a_status_attribute_keeps_working(self):
        assert launch_angle_withheld_reason(SimpleNamespace(accepted=True, angle_deg=18.5)) is None

    def test_none_status_on_an_object_that_has_one_is_withheld(self):
        legacy = SimpleNamespace(accepted=True, angle_deg=18.5, status=None)
        assert launch_angle_withheld_reason(legacy) == "unrecognised_accepted_status:None"


class TestRuntimeLabel:
    """The label this gate acts on comes from the runtime's own recovery pass."""

    def _guided(self, monkeypatch, baseline, candidates=None, error=None):
        def find(*_args, **_kwargs):
            if error is not None:
                raise error
            return candidates or []

        monkeypatch.setattr(runtime_module, "find_recovery_candidates", find)
        this = SimpleNamespace(
            net_range_m=5.0,
            tx_order=None,
            tdm_sign_policy=None,
            horizontal_phase_reference_rad=None,
        )
        return runtime_module.IWR6843Runtime._ops_guided_measurement(
            this,
            b"raw",
            None,
            ball_speed_mph=100.0,
            club="9i",
            baseline=baseline,
            prepared=SimpleNamespace(vertical=None),
        )

    def test_speed_consistent_result_is_untouched(self, monkeypatch):
        baseline = _result("accepted")
        assert self._guided(monkeypatch, baseline) is baseline

    def test_disagreement_with_no_candidate_keeps_the_angle_under_a_warning(self, monkeypatch):
        baseline = replace(_result("accepted", angle=GHOST_ANGLE), track_speed_mph=130.0)
        result = self._guided(monkeypatch, baseline)
        assert result.status == "accepted_track_speed_warning"
        assert result.angle_deg == GHOST_ANGLE and result.accepted
        assert launch_angle_withheld_reason(result) == UNRESOLVED_TRACK_SPEED_REASON

    def test_failed_recovery_search_keeps_the_angle_under_a_warning(self, monkeypatch):
        baseline = replace(_result("accepted", angle=GHOST_ANGLE), track_speed_mph=130.0)
        result = self._guided(monkeypatch, baseline, error=RuntimeError("search failed"))
        assert result.status == "accepted_track_speed_warning"
        assert launch_angle_withheld_reason(result) == UNRESOLVED_TRACK_SPEED_REASON

    def test_missing_track_speed_cannot_be_corroborated(self, monkeypatch):
        baseline = replace(_result("accepted"), track_speed_mph=None)
        result = self._guided(monkeypatch, baseline)
        assert result.status == "accepted_track_speed_warning"
        assert launch_angle_withheld_reason(result) == UNRESOLVED_TRACK_SPEED_REASON

    def test_boundary_of_the_fifteen_percent_tolerance(self, monkeypatch):
        inside = replace(_result("accepted"), track_speed_mph=115.0)
        outside = replace(_result("accepted"), track_speed_mph=115.1)
        assert self._guided(monkeypatch, inside).status == "accepted"
        assert self._guided(monkeypatch, outside).status == "accepted_track_speed_warning"


class TestShot:
    @pytest.mark.parametrize("status", ["accepted", "accepted_ops_guided"])
    def test_corroborated_results_become_the_radar_angle(self, harness, status):
        harness.install(_result(status))
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.launch_angle_vertical == pytest.approx(TRUE_ANGLE)
        assert shot.launch_angle_vertical_source == "radar"
        assert _iwr_status(harness) == {
            "state": "accepted",
            "reason": "accepted",
            "angle_deg": TRUE_ANGLE,
        }
        assert harness.logged[0]["measurement"]["status"] == status

    def test_single_channel_recovery_is_used_at_lower_confidence(self, harness):
        harness.install(_result("accepted_ops_guided"))
        corroborated = _shot()
        server_module._process_iwr6843_angle(corroborated)

        harness.emitted.clear()
        harness.install(_result("accepted_ops_guided_single_channel", single_channel=True))
        single = _shot()
        server_module._process_iwr6843_angle(single)

        assert single.launch_angle_vertical_source == "radar"
        assert (
            single.launch_angle_vertical_confidence < corroborated.launch_angle_vertical_confidence
        )
        assert SINGLE_CHANNEL_CONFIDENCE_FACTOR < 1.0

    def test_unresolved_disagreement_does_not_become_the_shot_angle(self, harness):
        harness.install(_result("accepted_track_speed_warning", angle=GHOST_ANGLE))
        shot = _shot()
        server_module._process_iwr6843_angle(shot)

        assert shot.launch_angle_vertical is None
        assert shot.launch_angle_vertical_source is None
        assert shot.launch_angle_vertical_confidence is None
        assert shot.angle_source is None
        assert shot.launch_angle_horizontal is None
        assert shot.ball_speed_mph == 100.0  # the OPS shot survives

    def test_withheld_angle_and_status_stay_in_the_log_and_the_status_row(self, harness):
        harness.install(_result("accepted_track_speed_warning", angle=GHOST_ANGLE))
        server_module._process_iwr6843_angle(_shot())

        assert _iwr_status(harness) == {
            "state": "rejected",
            "reason": UNRESOLVED_TRACK_SPEED_REASON,
            "angle_deg": GHOST_ANGLE,
        }
        logged = harness.logged[0]["measurement"]
        assert logged["status"] == "accepted_track_speed_warning"
        assert logged["launch_angle_deg"] == GHOST_ANGLE
        assert harness.logged[0]["capture_bytes"] == 3  # raw capture still recorded

    def test_horizontal_proxy_from_a_withheld_result_is_not_promoted(self, harness):
        harness.install(
            _result(
                "accepted_track_speed_warning",
                angle=GHOST_ANGLE,
                horizontal_deg=2.25,
                horizontal_confidence=0.9,
                horizontal_status="hlcmf_v1_accepted",
            )
        )
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.launch_angle_horizontal is None
        assert shot.launch_angle_horizontal_source is None

    def test_club_path_candidates_are_still_published_as_experimental(self, harness):
        club_path = SimpleNamespace(
            accepted=False,
            status="rejected_phase_span",
            path_deg=None,
            candidate_path_deg=5.8,
            candidate_path_status="candidate_available",
            candidate_attack_angle_deg=-4.9,
            attack_angle_status="candidate_available",
            to_dict=lambda: {"status": "rejected_phase_span"},
        )
        harness.install(_result("accepted_track_speed_warning", angle=GHOST_ANGLE), club_path)
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.experimental_club_path_deg == 5.8
        assert shot.launch_angle_vertical is None

    def test_unrecognised_accepted_status_is_withheld(self, harness):
        harness.install(_result("accepted_something_new", angle=GHOST_ANGLE))
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.launch_angle_vertical is None
        assert (
            _iwr_status(harness)["reason"] == "unrecognised_accepted_status:accepted_something_new"
        )

    def test_opt_out_restores_the_previous_behaviour(self, harness, monkeypatch):
        monkeypatch.setattr(server_module, "withhold_unresolved_track_speed", False)
        harness.install(_result("accepted_track_speed_warning", angle=GHOST_ANGLE))
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.launch_angle_vertical == pytest.approx(GHOST_ANGLE)
        assert shot.launch_angle_vertical_source == "radar"

    def test_rejected_and_missing_measurements_are_unchanged(self, harness):
        harness.install(_result("rejected_track_quality"))
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.launch_angle_vertical is None
        assert _iwr_status(harness) == {"state": "rejected", "reason": "rejected_track_quality"}

        harness.emitted.clear()
        harness.install(None)
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        assert shot.launch_angle_vertical is None
        assert _iwr_status(harness) == {"state": "rejected", "reason": "no LCMF measurement"}


class TestSpeedCorrection:
    """The cosine correction reads the shot's launch angle, whatever its quality."""

    @pytest.fixture(autouse=True)
    def _finalize_env(self, monkeypatch):
        server_module._reset_shot_sequence()
        monkeypatch.setattr(server_module, "monitor", None)
        monkeypatch.setattr(server_module, "kld7_vertical", None)
        monkeypatch.setattr(server_module, "kld7_horizontal", None)
        monkeypatch.setattr(server_module, "camera_capture_runtime", None)
        monkeypatch.setattr(server_module, "debug_mode", False)
        monkeypatch.setattr(server_module, "sim_connectors", [])
        monkeypatch.setattr(server_module, "ballistics_enabled", True)
        monkeypatch.setattr(server_module, "calculated_spin_enabled", True)
        monkeypatch.setattr(server_module, "ball_speed_correction_enabled", True)
        monkeypatch.setattr(server_module, "ball_speed_correction_distance_ft", 6.0)
        monkeypatch.setattr(server_module, "ball_speed_correction_ball_above_radar_ft", -0.33)

    def _finalized(self, harness, measurement):
        harness.install(measurement)
        shot = _shot()
        server_module._process_iwr6843_angle(shot)
        server_module._finalize_shot_detected(shot, emit_event="shot")
        return shot

    def test_a_ghost_angle_would_change_corrected_speed_spin_and_carry(self, harness, monkeypatch):
        monkeypatch.setattr(server_module, "withhold_unresolved_track_speed", False)
        good = self._finalized(harness, _result("accepted", angle=TRUE_ANGLE))
        ghost = self._finalized(harness, _result("accepted_track_speed_warning", angle=GHOST_ANGLE))

        assert ghost.launch_angle_vertical_source == "radar"  # the old behaviour
        assert ghost.ball_speed_raw_mph == good.ball_speed_raw_mph == 100.0
        assert ghost.ball_speed_mph - good.ball_speed_mph > 2.0
        assert ghost.spin_source == "calculated"
        assert ghost.spin_rpm > 1.5 * good.spin_rpm
        assert abs(ghost.carry_spin_adjusted - good.carry_spin_adjusted) > 5.0

    def test_withheld_ghost_angle_never_reaches_speed_spin_or_carry(self, harness):
        shot = self._finalized(harness, _result("accepted_track_speed_warning", angle=GHOST_ANGLE))

        assert shot.launch_angle_vertical_source == "estimated"
        assert shot.launch_angle_vertical != pytest.approx(GHOST_ANGLE)
        assert shot.ball_speed_raw_mph == 100.0
        # Corrected with the estimated angle, exactly as for any withheld radar result.
        assert shot.ball_speed_mph == pytest.approx(
            correct_ball_speed(100.0, shot.launch_angle_vertical, 6.0, -0.33)
        )
        assert shot.ball_speed_mph != pytest.approx(
            correct_ball_speed(100.0, GHOST_ANGLE, 6.0, -0.33)
        )
        # Calculated spin needs a measured angle, so it does not run on the estimate.
        assert shot.spin_source != "calculated"

    def test_withheld_result_finalizes_like_an_ordinary_rejection(self, harness):
        withheld = self._finalized(
            harness, _result("accepted_track_speed_warning", angle=GHOST_ANGLE)
        )
        rejected = self._finalized(harness, _result("rejected_track_quality", angle=None))
        for field in (
            "launch_angle_vertical",
            "launch_angle_vertical_source",
            "launch_angle_vertical_confidence",
            "ball_speed_mph",
            "ball_speed_raw_mph",
            "spin_rpm",
            "spin_source",
            "carry_spin_adjusted",
        ):
            assert getattr(withheld, field) == getattr(rejected, field), field
