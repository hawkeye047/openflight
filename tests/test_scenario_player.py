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
    return [r for r in records if r["kind"] == "event" and r["event"] != "session_state"][-1][
        "payload"
    ]["shot"]


def test_every_fixture_regenerates_byte_for_byte(built):
    names = {p.stem for p in FIXTURES.glob("*.jsonl")}
    assert names == set(built)
    for name, records in built.items():
        text = "".join(json.dumps(r, sort_keys=True) + "\n" for r in records)
        assert text == (FIXTURES / f"{name}.jsonl").read_text(), name
    assert json.loads((FIXTURES / "manifest.json").read_text()) == sp.manifest()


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
    for name, value in before.items():
        assert getattr(server_module, name) is value, name
    assert server_module.socketio.emit == emit
    assert server_module.socketio.start_background_task == background


class TestRawLevel:
    """Synthetic raw data through the real algorithms. These record what the code did."""

    def test_clean_targets_give_a_provisional_then_a_final_event(self):
        for name, truth_deg in (("raw_normal_iron", 18.0), ("raw_normal_fast", 12.0)):
            records = _load(name)
            assert [r["event"] for r in records] == ["shot", "shot_update"]
            assert records[0]["payload"]["pending"] == {"iwr6843": True}
            assert records[0]["payload"]["shot"]["launch_angle_vertical"] is None
            shot = _final(records)
            quality = shot["launch_angle_vertical_quality"]
            assert (quality["outcome"], quality["status"]) == ("used", "accepted")
            assert quality["channel_support"] == "multiple"
            assert shot["launch_angle_vertical"] == pytest.approx(truth_deg, abs=1.5)
            assert shot["ball_speed_correction"]["radial_mph"] == shot["ball_speed_raw_mph"]

    def test_real_channel_names_are_not_the_shorthand_used_in_injected_fixtures(self):
        quality = _final(_load("raw_normal_iron"))["launch_angle_vertical_quality"]
        assert quality["channels_used"] == ["channel_two8_deg", "channel_four4_path_tdm_deg"]

    def test_a_speed_disagreement_is_withheld_when_recovery_cannot_run(self):
        shot = _final(_load("raw_speed_dispute_adc_dump"))
        quality = shot["launch_angle_vertical_quality"]
        assert quality["status"] == "accepted_track_speed_warning"
        assert quality["outcome"] == "withheld"
        assert shot["launch_angle_vertical_source"] == "estimated"

    def test_the_real_recovery_search_accepts_a_track_at_a_speed_the_data_does_not_hold(self):
        """Recorded behaviour, not a requirement. The dump holds one 100.7 mph target."""
        shot = _final(_load("raw_speed_dispute_snapshot_dump"))
        quality = shot["launch_angle_vertical_quality"]
        assert quality["status"] == "accepted_ops_guided_single_channel"
        assert quality["track_speed_mph"] == pytest.approx(130.0, abs=1.0)
        assert quality["channel_support"] == "single"
        assert shot["launch_angle_vertical_source"] == "radar"  # upstream publishes it

    def test_a_floor_reflection_biases_an_angle_that_still_passes_every_gate(self):
        clean = _final(_load("raw_normal_iron"))["launch_angle_vertical"]
        reflected = _final(_load("raw_floor_reflection"))
        assert reflected["launch_angle_vertical_quality"]["channel_support"] == "multiple"
        assert reflected["launch_angle_vertical"] - clean > 1.5

    def test_a_noise_only_buffer_produces_no_public_event_at_all(self):
        records = _load("raw_ops_noise_only")
        assert [r["kind"] for r in records] == ["note"]
        assert records[0]["note"] == "accepted_trigger_produced_no_shot_and_no_public_event"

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
        assert [r["event"] for r in _load("replayed_out_of_order")] == ["shot_update", "shot"]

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
