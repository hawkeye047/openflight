"""Commanded OPS243 settings evidence stays true to each captured buffer.

Real server config handler, real monitor loop, real sound trigger, real
OPS243 driver command path and real JSONL. Only the serial port and the
signal processing are faked. Software verification only: no radar is involved.
"""

import json
from datetime import datetime

import pytest

import openflight.server as server_module
from openflight.rolling_buffer import IQCapture, RollingBufferMonitor
from openflight.rolling_buffer import monitor as monitor_module
from openflight.session_logger import SessionLogger

BUFFER_TYPES = ("rolling_buffer_capture", "rejected_capture", "failed_capture")


class FakeSerial:
    """Records every command written and answers power commands."""

    is_open = True

    def __init__(self):
        self.sent = []
        self.fail = set()
        self.short = {}  # command -> byte count the port claims to have written
        self.reply_fail = set()  # commands whose reply read raises
        self.no_count = False  # an older port that returns None from write()
        self._rx = b""
        self._reply_broken = False

    @property
    def in_waiting(self):
        if self._reply_broken:
            raise OSError(5, "Input/output error")
        return len(self._rx)

    def read(self, size=1):
        data, self._rx = self._rx[:size], self._rx[size:]
        return data

    def write(self, data):
        text = data.decode("ascii")
        if text in self.fail:
            raise OSError(5, "Input/output error")
        if text in self.short:
            return self.short[text]  # nothing recorded as sent, no reply
        self.sent.append(text)
        self._reply_broken = text in self.reply_fail
        if self.no_count:
            self._rx += b"{}\n"
            return None
        if len(text) == 2 and text[0] == "P" and text[1].isdigit():
            self._rx += f'{{"synthetic_reply":"{text}"}}\n'.encode("ascii")
        else:
            self._rx += b"{}\n"
        return len(data)

    def reset_input_buffer(self):
        self._rx = b""

    def flush(self):
        return None


class _Loose:
    def __init__(self, **values):
        self.__dict__.update(values)

    def __getattr__(self, _name):
        return None


class Rig:
    """One monitor with a fake serial port and scripted radar replies."""

    def __init__(self, tmp_path, monkeypatch):
        self.logger = SessionLogger(log_dir=tmp_path, enabled=True)
        monkeypatch.setattr(monitor_module, "get_session_logger", lambda: self.logger)
        monkeypatch.setattr(server_module, "get_session_logger", lambda: self.logger)
        monkeypatch.setattr("openflight.session_logger.get_session_logger", lambda: self.logger)
        monkeypatch.setattr(monitor_module.time, "sleep", lambda _delay: None)
        monkeypatch.setattr(server_module.socketio, "emit", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(server_module, "mock_mode", False)
        monkeypatch.setattr(server_module, "radar_config", {"transmit_power": 0})

        self.monitor = RollingBufferMonitor(port=None, trigger_type="sound")
        self.serial = FakeSerial()
        self.monitor.radar.serial = self.serial
        monkeypatch.setattr(server_module, "monitor", self.monitor)
        self.logger.start_session(mode="rolling-buffer", trigger_type="sound")

        self.kinds = []
        self.current = None
        self.during_processing = None
        self.count = 0
        radar, trigger, processor = self.monitor.radar, self.monitor.trigger, self.monitor.processor

        def wait_for_hardware_trigger(timeout=30.0, cancel_event=None, on_first_byte=None):
            if not self.kinds:
                self.monitor._running = False
                return ""
            self.current = self.kinds.pop(0)
            on_first_byte()
            return "reply"

        def parse_capture(_response, **_kwargs):
            self.count += 1
            return IQCapture(
                sample_time=float(self.count),
                trigger_time=self.count + 0.1024,
                i_samples=[2048 + self.count] * 4096,
                q_samples=[2048] * 4096,
            )

        def process_standard(_capture):
            speed = 0.0 if self.current == "rejected" else 150.0
            return _Loose(readings=[_Loose(is_outbound=True, speed_mph=speed, magnitude=10.0)])

        def process_capture(*_args, **_kwargs):
            if self.during_processing:
                hook, self.during_processing = self.during_processing, None
                hook()
            if self.current == "failed":
                return None
            return _Loose(ball_speed_mph=150.0, timeline=_Loose(readings=[]))

        monkeypatch.setattr(radar, "wait_for_hardware_trigger", wait_for_hardware_trigger)
        monkeypatch.setattr(radar, "rearm_rolling_buffer", lambda *_a, **_k: None)
        monkeypatch.setattr(processor, "parse_capture", parse_capture)
        monkeypatch.setattr(processor, "process_standard", process_standard)
        monkeypatch.setattr(processor, "process_capture", process_capture)
        monkeypatch.setattr(trigger, "_post_dump_housekeeping", lambda *_a, **_k: None)
        monkeypatch.setattr(trigger, "_apply_provisional_timestamp", lambda *_a, **_k: None)
        self.monitor._create_shot = lambda processed: _Loose(
            ball_speed_mph=processed.ball_speed_mph, timestamp=datetime.now()
        )
        self.monitor._diagnostic_callback = None

    def startup(self):
        """What sound-mode startup sends, including the frozen P3."""
        self.monitor._configure_after_connect()
        self.monitor._report_ops243_settings()

    def capture(self, *kinds, during_processing=None):
        self.kinds = list(kinds)
        self.during_processing = during_processing
        self.monitor._running = True
        self.monitor._capture_loop()

    def reinitialize(self, monkeypatch):
        monkeypatch.setattr(self.monitor, "stop", lambda: None)
        monkeypatch.setattr(self.monitor, "start", lambda **_kwargs: None)
        self.monitor._running = True
        result = server_module.handle_reinitialize_radar()
        self.monitor._running = False
        return result

    def entries(self):
        path = self.logger.session_path
        self.logger.end_session()
        return [json.loads(line) for line in path.read_text().strip().split("\n")]


def power(entry):
    commanded = entry["ops243_commanded"]["transmit_power"]
    return commanded["command"], commanded["status"]


@pytest.fixture(name="rig")
def _rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def test_each_buffer_reports_the_power_commanded_when_it_was_captured(rig, monkeypatch):
    rig.startup()
    rig.capture("accepted", "rejected", "failed")

    server_module.handle_set_radar_config({"transmit_power": 5})
    rig.capture("failed", "accepted", "rejected")

    assert rig.reinitialize(monkeypatch)["ok"] is True  # startup path: commands P3 again
    rig.capture("rejected", "failed", "accepted")

    entries = rig.entries()
    buffers = [e for e in entries if e["type"] in BUFFER_TYPES]
    assert [(e["type"], *power(e)) for e in buffers] == [
        ("rolling_buffer_capture", "P3", "sent"),
        ("rejected_capture", "P3", "sent"),
        ("failed_capture", "P3", "sent"),
        ("failed_capture", "P5", "sent"),
        ("rolling_buffer_capture", "P5", "sent"),
        ("rejected_capture", "P5", "sent"),
        ("rejected_capture", "P3", "sent"),
        ("failed_capture", "P3", "sent"),
        ("rolling_buffer_capture", "P3", "sent"),
    ]
    assert [e["trigger_id"] for e in buffers] == list(range(1, 10))
    assert [c for c in rig.serial.sent if c[0] == "P"] == ["P3", "P5", "P3"]
    for entry in buffers:
        assert entry["ops243_readback"] == {
            "available": False,
            "transmit_power": None,
            "reason": "readback_not_implemented",
        }
    settings = [power(e) for e in entries if e["type"] == "radar_settings"]
    assert settings == [("P3", "sent"), ("P5", "sent"), ("P3", "sent")]
    raw = buffers[3]["ops243_commanded"]["transmit_power"]["radar_reply_raw"]
    assert raw == '{"synthetic_reply":"P5"}'


def test_a_change_during_processing_does_not_alter_the_buffer_already_captured(rig):
    rig.startup()

    rig.capture(
        "accepted",
        "failed",
        during_processing=lambda: server_module.handle_set_radar_config({"transmit_power": 5}),
    )

    buffers = [e for e in rig.entries() if e["type"] in BUFFER_TYPES]
    assert [(e["type"], *power(e)) for e in buffers] == [
        ("rolling_buffer_capture", "P3", "sent"),  # captured before the change
        ("failed_capture", "P5", "sent"),
    ]


def test_a_command_that_fails_to_send_is_reported_as_failed_not_as_in_effect(rig):
    rig.startup()
    server_module.handle_set_radar_config({"transmit_power": 5})
    rig.serial.fail.add("P6")

    server_module.handle_set_radar_config({"transmit_power": 6})
    rig.capture("failed", "accepted", "rejected")

    entries = rig.entries()
    assert server_module.radar_config["transmit_power"] == 5  # not updated by a failed command
    for entry in [e for e in entries if e["type"] in BUFFER_TYPES]:
        commanded = entry["ops243_commanded"]["transmit_power"]
        assert (commanded["command"], commanded["status"]) == ("P6", "send_failed")
        assert "Input/output error" in commanded["error"]
        assert commanded["last_sent"] == {"level": 5, "command": "P5"}
    assert [power(e) for e in entries if e["type"] == "radar_settings"][-1] == (
        "P6",
        "send_failed",
    )


def test_reinitialization_that_fails_leaves_the_failed_command_on_record(rig, monkeypatch):
    rig.startup()
    server_module.handle_set_radar_config({"transmit_power": 5})
    rig.serial.fail.add("P3")

    assert rig.reinitialize(monkeypatch)["ok"] is False
    rig.capture("failed")

    buffer = next(e for e in rig.entries() if e["type"] == "failed_capture")
    commanded = buffer["ops243_commanded"]["transmit_power"]
    assert (commanded["command"], commanded["status"]) == ("P3", "send_failed")
    assert commanded["last_sent"] == {"level": 5, "command": "P5"}


def test_a_reply_error_after_a_complete_write_is_not_a_failed_send(rig):
    """Codex's first case: write(b"P3") returns 2, then reading the reply raises."""
    rig.startup()
    server_module.handle_set_radar_config({"transmit_power": 5})
    rig.serial.reply_fail.add("P6")

    with pytest.raises(OSError):
        rig.monitor.radar.set_transmit_power(6)
    commanded = rig.monitor.radar.commanded_transmit_power
    assert (commanded["command"], commanded["status"]) == ("P6", "sent_reply_failed")
    assert (commanded["phase"], commanded["bytes_written"], commanded["bytes_expected"]) == (
        "reply",
        2,
        2,
    )
    assert commanded["write_verified"] is True
    assert commanded["hardware_state"] == "unknown"
    assert "radar_reply_raw" not in commanded
    assert commanded["last_sent"] == {"level": 5, "command": "P5"}
    assert rig.serial.sent[-1] == "P6"  # the bytes did go out

    # the buffer captured afterwards carries that evidence unchanged
    rig.serial.reply_fail.clear()
    rig.serial._reply_broken = False
    rig.capture("accepted")
    buffer = next(e for e in rig.entries() if e["type"] == "rolling_buffer_capture")
    assert buffer["ops243_commanded"]["transmit_power"] == commanded

    # and a later write failure names P6, not P5, as the last complete command
    rig.serial.fail.add("P2")
    with pytest.raises(OSError):
        rig.monitor.radar.set_transmit_power(2)
    later = rig.monitor.radar.commanded_transmit_power
    assert (later["status"], later["phase"], later["bytes_written"]) == ("send_failed", "write", 0)
    assert later["last_sent"] == {"level": 6, "command": "P6"}


def test_a_short_write_is_never_recorded_as_sent(rig):
    """Codex's second case: write(b"P5") returns 1 of 2, then an empty reply."""
    rig.startup()  # P3
    rig.serial.short["P5"] = 1

    server_module.handle_set_radar_config({"transmit_power": 5})
    commanded = rig.monitor.radar.commanded_transmit_power
    assert (commanded["command"], commanded["status"]) == ("P5", "send_incomplete")
    assert (commanded["phase"], commanded["bytes_written"], commanded["bytes_expected"]) == (
        "write",
        1,
        2,
    )
    assert "wrote 1 of 2 bytes" in commanded["error"]
    assert commanded["hardware_state"] == "unknown"
    assert commanded["last_sent"] == {"level": 3, "command": "P3"}
    assert server_module.radar_config["transmit_power"] != 5  # config not updated
    assert rig.serial.sent.count("P5") == 0  # no retry

    rig.capture("accepted", "failed")
    for entry in [e for e in rig.entries() if e["type"] in BUFFER_TYPES]:
        assert power(entry) == ("P5", "send_incomplete")
        assert entry["ops243_commanded"]["transmit_power"]["last_sent"] == {
            "level": 3,
            "command": "P3",
        }


@pytest.mark.parametrize("claimed", [0, 1, 3])
def test_any_count_other_than_the_full_command_is_incomplete(rig, claimed):
    rig.startup()
    rig.serial.short["P4"] = claimed
    with pytest.raises(OSError, match=f"wrote {claimed} of 2 bytes"):
        rig.monitor.radar.set_transmit_power(4)
    assert rig.monitor.radar.commanded_transmit_power["status"] == "send_incomplete"


def test_a_port_that_reports_no_count_is_sent_but_unverified(rig):
    rig.startup()
    rig.serial.no_count = True
    rig.monitor.radar.set_transmit_power(4)
    commanded = rig.monitor.radar.commanded_transmit_power
    assert (commanded["status"], commanded["phase"]) == ("sent", "complete")
    assert commanded["bytes_written"] is None and commanded["write_verified"] is False


def test_a_normal_command_records_a_verified_complete_write(rig):
    rig.startup()
    commanded = rig.monitor.radar.commanded_transmit_power
    assert (commanded["command"], commanded["status"], commanded["phase"]) == (
        "P3",
        "sent",
        "complete",
    )
    assert (
        commanded["bytes_written"],
        commanded["bytes_expected"],
        commanded["write_verified"],
    ) == (2, 2, True)
    assert "hardware_state" not in commanded and "last_sent" not in commanded
