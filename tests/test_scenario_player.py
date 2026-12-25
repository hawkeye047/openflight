"""The scenario player: deterministic, honest about its level, and leaves the server as it found it.

Synthetic data only. Nothing here is evidence of accuracy on hardware.
"""

import json
from pathlib import Path

import pytest

import openflight.server as server_module
from openflight.scenario import player as sp

FIXTURES = Path(__file__).parent / "fixtures" / "scenario_player"


@pytest.fixture(scope="module", name="built")
def _built():
    return sp.build_all()


def _load(name: str) -> list[dict]:
    return [json.loads(line) for line in (FIXTURES / f"{name}.jsonl").read_text().splitlines()]


def _final(records: list[dict]) -> dict:
    return [r for r in records if r["kind"] == "event" and r["event"] in ("shot", "shot_update")][
        -1
    ]["payload"]["shot"]


def _same(expected, actual, where=""):
    """Exact for structure, labels, order and decisions; 1e-9 relative for floats.

    Floating-point results differ in the last digits between platforms and
    numerical libraries, so byte equality is not a portable requirement.
    """
    if isinstance(expected, float) and isinstance(actual, float):
        assert actual == pytest.approx(expected, rel=1e-9, abs=1e-9), where
    elif isinstance(expected, dict):
        assert isinstance(actual, dict) and expected.keys() == actual.keys(), where
        for key, value in expected.items():
            _same(value, actual[key], f"{where}.{key}")
    elif isinstance(expected, list):
        assert isinstance(actual, list) and len(expected) == len(actual), where
        for index, (left, right) in enumerate(zip(expected, actual)):
            _same(left, right, f"{where}[{index}]")
    else:
        assert type(expected) is type(actual) and expected == actual, where


def test_every_fixture_regenerates(built):
    names = {p.stem for p in FIXTURES.glob("*.jsonl")}
    assert names == set(built)
    for name, records in built.items():
        _same(_load(name), json.loads(json.dumps(records)), name)
    assert json.loads((FIXTURES / "manifest.json").read_text()) == sp.manifest()


def test_the_comparison_is_exact_about_everything_but_float_noise():
    base = {"a": [{"status": "accepted", "angle": 18.5, "n": 4, "flag": True}]}
    _same(base, {"a": [{"status": "accepted", "angle": 18.5 + 5e-12, "n": 4, "flag": True}]})
    for wrong in (
        {"a": [{"status": "accepted", "angle": 18.5001, "n": 4, "flag": True}]},
        {"a": [{"status": "rejected", "angle": 18.5, "n": 4, "flag": True}]},
        {"a": [{"status": "accepted", "angle": 18.5, "n": 4.0, "flag": True}]},
        {"a": [{"status": "accepted", "angle": 18.5, "n": 4, "flag": 1}]},
        {"a": [{"status": "accepted", "angle": 18.5, "n": 4}]},
        {"a": []},
    ):
        with pytest.raises(AssertionError):
            _same(base, wrong)


def test_every_record_states_its_level_and_matches_its_name(built):
    kinds = {"raw": 1, "injected": 2, "replayed": 3}
    for name, records in built.items():
        level = kinds[name.split("_")[0]]
        assert records, name
        assert {r["level"] for r in records} == {level}, name
        assert [r["seq"] for r in records] == list(range(1, len(records) + 1)), name
        assert all(r["kind"] in ("event", "note", "transport") for r in records)


def test_manifest_names_what_each_level_bypasses():
    manifest = sp.manifest()
    assert manifest["origin"] == "synthetic"
    assert set(manifest["bypassed"]) == {"raw", "injected", "replayed"}
    assert all(manifest["bypassed"].values())
    assert {s["name"] for s in manifest["scenarios"]} == {p.stem for p in FIXTURES.glob("*.jsonl")}
    assert "OPS243 signal processing and shot creation" in manifest["bypassed"]["injected"]
    assert not any("signal processing" in stage for stage in manifest["bypassed"]["raw"])


def test_the_player_restores_the_server_it_borrowed():
    before = {
        name: getattr(server_module, name)
        for name in ("monitor", "iwr6843_runtime", "get_session_logger", "get_profile_store")
    }
    emit, background = server_module.socketio.emit, server_module.socketio.start_background_task
    sp.run_scenario(next(s for s in sp.SCENARIOS if s.name == "injected_two_channels"))
    assert server_module._SHOT_ENRICHMENT_DEADLINE_S == 20.0
    sp.run_scenario(next(s for s in sp.SCENARIOS if s.name == "injected_enrichment_deadline"))
    sp.run_scenario(next(s for s in sp.SCENARIOS if s.name == "raw_ops_noise_only"))
    assert server_module._SHOT_ENRICHMENT_DEADLINE_S == 20.0
    for name, value in before.items():
        assert getattr(server_module, name) is value, name
    assert server_module.socketio.emit == emit
    assert server_module.socketio.start_background_task == background


def _input(records: list[dict]) -> dict:
    return next(r["detail"] for r in records if r.get("note") == "synthetic_input")


class TestRawLevel:
    """Synthetic raw data through the real algorithms. These record what the code did."""

    def test_every_raw_dump_states_its_signal_level_and_saturation(self):
        for path in FIXTURES.glob("raw_*.jsonl"):
            records = _load(path.stem)
            if path.stem in ("raw_ops_noise_only", "raw_loop_normal", "raw_truncated_angle_dump"):
                continue
            detail = _input(records)
            saturated = path.stem.startswith("raw_saturated")
            assert (detail["iq16_endpoint_components"] > 0) is saturated, path.stem
            assert (detail["snr_db"] is None) is saturated, path.stem

    def test_clean_targets_give_a_provisional_then_a_final_event(self):
        for name, truth_deg in (("raw_normal_iron", 18.0), ("raw_normal_fast", 12.0)):
            events = [r for r in _load(name) if r["kind"] == "event"]
            assert [r["event"] for r in events] == ["shot", "shot_update"]
            assert events[0]["payload"]["pending"] == {"iwr6843": True}
            assert events[0]["payload"]["shot"]["launch_angle_vertical"] is None
            assert "pending" not in events[1]["payload"]
            shot = _final(events)
            quality = shot["launch_angle_vertical_quality"]
            assert (quality["outcome"], quality["status"]) == ("used", "accepted")
            assert quality["channel_support"] == "multiple"
            assert shot["launch_angle_vertical"] == pytest.approx(truth_deg, abs=1.0)
            assert shot["ball_speed_correction"]["radial_mph"] == shot["ball_speed_raw_mph"]

    def test_real_channel_names_are_not_the_shorthand_used_in_injected_fixtures(self):
        quality = _final(_load("raw_normal_iron"))["launch_angle_vertical_quality"]
        assert quality["channels_used"] == ["channel_two8_deg", "channel_four4_path_tdm_deg"]

    def test_a_floor_reflection_alone_does_not_move_the_angle(self):
        clean = _final(_load("raw_normal_iron"))["launch_angle_vertical"]
        reflected = _final(_load("raw_floor_reflection"))["launch_angle_vertical"]
        assert abs(reflected - clean) < 0.2

    def test_saturation_with_a_reflection_moves_it_and_still_passes_every_gate(self):
        """Recorded behaviour. A combined stress case, not a model of a real floor."""
        control = _final(_load("raw_saturated_control"))
        reflected = _final(_load("raw_saturated_floor_reflection"))
        assert reflected["launch_angle_vertical"] - control["launch_angle_vertical"] > 1.5
        quality = reflected["launch_angle_vertical_quality"]
        assert (quality["status"], quality["channel_support"]) == ("accepted", "multiple")

    def test_a_speed_disagreement_is_withheld_when_recovery_cannot_run(self):
        shot = _final(_load("raw_speed_dispute_adc_dump"))
        quality = shot["launch_angle_vertical_quality"]
        assert quality["status"] == "accepted_track_speed_warning"
        assert quality["outcome"] == "withheld"
        assert shot["launch_angle_vertical_source"] == "estimated"

    def test_the_recovery_search_accepts_a_track_near_the_speed_it_was_told(self):
        """Recorded behaviour, not a requirement. The dump holds one 100.7 mph target."""
        shot = _final(_load("raw_speed_dispute_snapshot_dump"))
        quality = shot["launch_angle_vertical_quality"]
        assert quality["status"] == "accepted_ops_guided_single_channel"
        assert quality["track_speed_mph"] == pytest.approx(130.0, abs=2.0)
        assert quality["channel_support"] == "single"
        assert shot["launch_angle_vertical_source"] == "radar"  # upstream publishes it

    def test_a_guided_recovery_can_report_two_agreeing_channels(self):
        """Recorded behaviour. Two channels agree on an angle for a 150 mph ball that is not there."""
        records = _load("raw_speed_dispute_multi_channel")
        assert _input(records)["target_mph"] == pytest.approx(100.66, abs=0.01)
        shot = _final(records)
        quality = shot["launch_angle_vertical_quality"]
        assert quality["status"] == "accepted_ops_guided"
        assert quality["channel_support"] == "multiple"
        assert quality["outcome"] == "used"
        assert quality["track_speed_mph"] == pytest.approx(150.0, abs=2.0)
        assert shot["launch_angle_vertical_source"] == "radar"

    def test_a_ten_percent_speed_error_shifts_the_angle_without_any_warning(self):
        """Recorded behaviour. Inside the 15% gate nothing is flagged and no recovery runs."""
        clean = _final(_load("raw_normal_iron"))["launch_angle_vertical"]
        shot = _final(_load("raw_speed_within_tolerance"))
        quality = shot["launch_angle_vertical_quality"]
        assert (quality["status"], quality["channel_support"]) == ("accepted", "multiple")
        assert quality["recovery"] == "none"
        assert quality["ops_ball_speed_mph"] / quality["track_speed_mph"] == pytest.approx(
            1.095, abs=0.01
        )
        assert shot["launch_angle_vertical"] - clean > 2.5

    def test_a_buffer_with_no_ball_is_reported_by_the_real_capture_loop(self):
        records = _load("raw_ops_noise_only")
        assert [(r["event"], r["payload"].get("state")) for r in records[:2]] == [
            ("shot_processing", "calculating"),
            ("shot_processing", "failed"),
        ]
        diagnostic = records[2]
        assert diagnostic["event"] == "trigger_diagnostic"
        assert diagnostic["payload"]["accepted"] is False
        assert diagnostic["payload"]["reason"] == "processing_failed"
        assert not [r for r in records if r["event"] in ("shot", "shot_update")]

    def test_the_real_capture_loop_reports_a_clean_shot_as_accepted(self):
        records = _load("raw_loop_normal")
        assert [r["event"] for r in records] == [
            "shot_processing",
            "trigger_diagnostic",
            "shot",
            "shot_update",
        ]
        assert records[1]["payload"]["accepted"] is True
        assert _final(records)["launch_angle_vertical_quality"]["status"] == "accepted"

    def test_a_truncated_angle_dump_is_a_processing_failure_and_the_shot_survives(self):
        shot = _final(_load("raw_truncated_angle_dump"))
        assert shot["launch_angle_vertical_quality"]["outcome"] == "processing_failed"
        assert shot["launch_angle_vertical_source"] == "estimated"
        assert shot["ball_speed_raw_mph"] == pytest.approx(100.7, abs=0.2)


class TestInjectedLevel:
    @pytest.mark.parametrize(
        ("name", "outcome", "support", "source"),
        [
            ("injected_two_channels", "used", "multiple", "radar"),
            ("injected_single_channel", "used", "single", "radar"),
            ("injected_speed_dispute", "withheld", "multiple", "estimated"),
            ("injected_impact_time_recovery", "used", "multiple", "radar"),
            ("injected_rejected", "rejected", "unknown", "estimated"),
            ("injected_no_capture", "no_capture", "unknown", "estimated"),
            ("injected_invalid_capture", "invalid_capture", "unknown", "estimated"),
            ("injected_processing_failed", "processing_failed", "unknown", "estimated"),
        ],
    )
    def test_outcomes(self, name, outcome, support, source):
        shot = _final(_load(name))
        quality = shot["launch_angle_vertical_quality"]
        assert (quality["outcome"], quality["channel_support"]) == (outcome, support)
        assert shot["launch_angle_vertical_source"] == source
        assert shot["ball_speed_correction"]["radial_mph"] == shot["ball_speed_raw_mph"] == 100.0

    def test_a_delayed_result_differs_only_in_its_timing(self):
        prompt, late = _load("injected_two_channels"), _load("injected_delayed_result")
        assert [r["payload"] for r in prompt] == [r["payload"] for r in late]
        assert (prompt[-1]["at_ms"], late[-1]["at_ms"]) == (4500, 15000)

    def test_a_missed_deadline_goes_straight_to_a_final_with_nothing_marking_it(self):
        records = _load("injected_enrichment_deadline")
        assert [(r["event"], r["at_ms"]) for r in records] == [("shot", 0), ("shot_update", 20000)]
        final = records[1]["payload"]
        assert "pending" not in final and "enrichment" not in final
        assert final["shot"]["launch_angle_vertical_source"] == "estimated"
        assert final["shot"].get("launch_angle_vertical_quality") is None

    def test_a_full_queue_takes_the_servers_own_skip_path(self):
        records = _load("injected_enrichment_queue_full")
        skipped = [r for r in records if r["payload"].get("enrichment")]
        assert skipped and all(
            r["payload"]["enrichment"]
            == {"status": "skipped", "reason": "queue_full", "hardware": ["iwr6843"]}
            for r in skipped
        )
        # Today the wire gives a skipped shot two updates and marks neither as the last.
        number = skipped[0]["payload"]["shot"]["shot_number"]
        updates = [
            r
            for r in records
            if r["event"] == "shot_update" and r["payload"]["shot"]["shot_number"] == number
        ]
        assert len(updates) == 2
        assert "launch_angle_vertical_quality" not in {
            k for k, v in updates[-1]["payload"]["shot"].items() if v is not None
        }


class TestReplayedLevel:
    def test_duplicates_are_exact_copies(self):
        records = _load("replayed_duplicate_delivery")
        assert len(records) == 4
        assert records[0]["payload"] == records[1]["payload"]
        assert records[2]["payload"] == records[3]["payload"]

    def test_out_of_order_puts_the_final_first(self):
        records = _load("replayed_out_of_order")
        assert [r["event"] for r in records] == ["shot_update", "shot"]
        assert [r["emitted_at_ms"] for r in records] == [4500, 0]
        assert [r["at_ms"] for r in records] == [4500, 4600]

    def test_delivery_time_never_runs_backwards_in_any_fixture(self):
        for path in FIXTURES.glob("*.jsonl"):
            times = [r["at_ms"] for r in _load(path.stem)]
            assert times == sorted(times), path.stem

    def test_disconnect_withholds_the_final_and_offers_the_servers_session_state(self):
        records = _load("replayed_disconnect_before_final")
        assert [r.get("action") or r["event"] for r in records] == [
            "shot",
            "disconnect",
            "shot_update",
            "reconnect",
            "session_state",
        ]
        assert [r["delivered"] for r in records] == [True, True, False, True, True]
        state = records[-1]["payload"]
        assert state["shots"][0] == records[2]["payload"]["shot"]
